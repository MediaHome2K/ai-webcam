#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
linux_motorized_camera_driver.py — Suivi de visage avec une caméra PTZ (V4L2).

Compatibilité caméra virtuelle : la disponibilité et la compatibilité de
v4l2loopback dépendent du noyau, de la configuration NixOS et du paquet choisi.
Vérifier les versions installées sur la machine cible ; ce script ne présume pas
qu'un module soit disponible ni qu'il fonctionne pour un noyau donné.


UTILISATION
-----------

Sur NixOS, lancer simplement le script : si les dépendances ordinaires manquent
et que nix-shell est disponible, le script écrit le shell.nix intégré dans un
fichier temporaire puis se relance dans ce shell. Le fallback ne fournit pas le
runtime HailoRT propriétaire ; voir nixos/README.md pour l'intégration NixOS.
Sur Debian et autres systèmes, les dépendances manquantes sont signalées sans
installation automatique.
Le marqueur
FOLLOW_ME_IN_NIX_SHELL empêche une relance infinie.

    python3 linux_motorized_camera_driver.py --no-reset --max-delta 200 --preview

Le modèle YuNet est téléchargé dans le cache de l'utilisateur au premier lancement.
Il peut aussi être sélectionné explicitement avec --model /chemin/vers/modele.onnx.
Pour l'IA objet, les modèles sont téléchargés selon le backend utilisé ; vérifiez
leurs licences avant toute redistribution.

Si plusieurs caméras PTZ sont détectées :

    ls -l /dev/v4l/by-id/
    python3 linux_motorized_camera_driver.py --device /dev/v4l/by-id/TON-PERIPHERIQUE-video-index0 \
      --no-reset --max-delta 200 --preview

Au lancement, le script réinitialise les moteurs (désactiver avec
--no-start-reset), puis ignore 12 images pour stabiliser l'exposition.
--no-reset désactive séparément le recentrage initial logiciel.
Le zoom automatique est actif par défaut (--no-auto-zoom pour le couper) ;
la cible est réglable avec --zoom-target-ratio.
Le tilt est inversé par défaut. Utiliser --no-invert-tilt pour désactiver
l'inversion ou --invert-pan pour inverser le pan.

CAMÉRA VIRTUELLE (VirtualVideo)
-------------------------------


Une seule application peut ouvrir la vraie caméra à la fois. Avec
VirtualVideo (activée via --virtual-video, l'entrée VirtualVideo du menu
tray ou la case "VirtualVideo (partager le flux)" des réglages), le script
recopie le flux capturé vers une caméra virtuelle v4l2loopback : les
autres logiciels (VLC, Cheese, navigateur, Zoom…) lisent alors la copie
tandis que le script garde la vraie caméra pour le pilotage PTZ.

Prérequis : le module kernel v4l2loopback doit être chargé avec un
périphérique configuré. Pour l'intégration NixOS réutilisable, consulter
nixos/README.md et le module services.follow-me.virtualVideo. Le numéro vidéo
et le libellé sont configurables. Vérifier que le paquet v4l2loopback existe
et est compatible avec le noyau sélectionné, puis reconstruire/redémarrer.
Pour un essai provisoire, utiliser sudo modprobe v4l2loopback devices=1
video_nr=10 card_label="CamPartagee" exclusive_caps=1. Le module doit être
chargé avant la session graphique et donc avant le service Follow Me. Donner
aussi à l'utilisateur les droits vidéo (par exemple le groupe video) et
ouvrir une nouvelle session.
Les autres applications ouvrent ensuite /dev/video10 (ou le numéro configuré) :

    vlc v4l2:///dev/video10

Si l'option est demandée mais qu'aucun périphérique loopback n'est
trouvé, un avertissement détaillé (bloc d'explication avec la
configuration NixOS ci-dessus) est affiché et le suivi continue sans
partage. Le nœud loopback est détecté automatiquement ; --virtual-device
permet de l'imposer.

Diagnostic :

    v4l2-ctl --device /dev/v4l/by-id/TON-PERIPHERIQUE-video-index0 --list-ctrls
    v4l2-ctl --list-devices

Important : la copie ne libère pas le nœud physique. Follow Me garde la
caméra physique ouverte pour capturer et piloter ; si WhatsApp ouvre ce même
nœud, « caméra occupée » est attendu. Dans WhatsApp, sélectionner explicitement
la caméra virtuelle « CamPartagee » (/dev/video10 dans l'exemple), jamais la
caméra physique. Avec exclusive_caps=1, le loopback n'annonce sa capacité de
capture qu'une fois le producteur démarré : attendre le message « VirtualVideo
active », puis fermer/réouvrir le sélecteur caméra de WhatsApp et choisir la
caméra virtuelle. Si elle n'apparaît pas, vérifier dans
`v4l2-ctl --list-devices` que /dev/video10 est bien le loopback et que le
navigateur/WhatsApp a le droit d'accéder aux périphériques vidéo (portail /
permissions de sandbox éventuels). Certains pilotes n'acceptent pas non plus
un descripteur de contrôles PTZ et une capture simultanés ; dans ce cas ce
pilote/cette caméra ne permet pas cette combinaison.

Arrêt : Ctrl+C ou touche q lorsque la prévisualisation est active.

# Installer + démarrer immédiatement avec la session graphique :
python3 linux_motorized_camera_driver.py --install-service

# Avec des options persistantes (elles sont figées dans l'unité) :
python3 linux_motorized_camera_driver.py --install-service --no-tray --no-reset --max-delta 200

# Vérifier :
systemctl --user status follow-me
journalctl --user -u follow-me -f

# Désinstaller :
python3 linux_motorized_camera_driver.py --uninstall-service

"""

import os
# Mesa Rusticl may hide Radeon devices unless the radeonsi driver is enabled.
# setdefault preserves any explicit user configuration.
os.environ.setdefault("RUSTICL_ENABLE", "radeonsi")
# The pystray backend is imported only by an isolated worker process.  Its
# AppIndicator backend supports StatusNotifier menus; XOrg does not.
os.environ["PYSTRAY_BACKEND"] = "appindicator"

import argparse
import ctypes
import configparser
import contextlib
import errno
import enum
import fcntl
import getpass
import glob
import importlib.util
import logging
import logging.handlers
import json
import queue
import math
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import tempfile
import unicodedata
from pathlib import Path

# Optional third-party dependencies are declared at module scope so startup
# probes and exception handling remain safe before the Nix environment re-exec.
try:
    import cv2
except ImportError:
    cv2 = None
try:
    import numpy as np
except ImportError:
    np = None
try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    Image = ImageDraw = ImageFont = None

# GTK4 is loaded lazily by require_gtk4() after any nix-shell re-exec; pystray
# runs in a child process so its GTK3/AppIndicator backend cannot conflict.
gi = None
Gtk = Gdk = GLib = Gio = None
pystray = None
_UNICODE_FONT_PATH = None
_UNICODE_FONT_PATH_SEARCHED = False
_UNICODE_FONT_CACHE = {}


class LifecycleState(enum.Enum):
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


class LifecycleMixin:
    """Small observable lifecycle shared by asynchronous owners."""
    def _set_lifecycle(self, state):
        self.lifecycle_state = state


# --- Hailo USB recovery ---
VID = "0b05"
PID = "1d6f"
SYS_USB = Path("/sys/bus/usb/devices")
STATE_FILE = Path.home() / ".local/state/hailo-usb-path"


def find_hailo():
    """Return the sysfs device name for the matching Hailo USB device, if present."""
    try:
        devices = SYS_USB.iterdir()
        for device in devices:
            try:
                vendor = (device / "idVendor").read_text(encoding="ascii").strip().lower()
                product = (device / "idProduct").read_text(encoding="ascii").strip().lower()
            except (FileNotFoundError, PermissionError):
                continue
            if vendor == VID and product == PID:
                return device.name
    except (FileNotFoundError, PermissionError):
        pass
    return None


def reset_device(path):
    """Re-authorize only the exact remembered USB VID/PID device."""
    if Path(path).name != path or path in (".", ".."):
        _log_print("Avertissement : nom de périphérique USB invalide ; écriture refusée.")
        return False
    authorized = SYS_USB / path / "authorized"
    for value in ("0\n", "1\n"):
        try:
            vendor = (SYS_USB / path / "idVendor").read_text(encoding="ascii").strip().lower()
            product = (SYS_USB / path / "idProduct").read_text(encoding="ascii").strip().lower()
        except (OSError, UnicodeError) as exc:
            _log_print(f"Avertissement : impossible de relire VID/PID USB pour {path} : {exc}")
            return False
        if vendor != VID or product != PID:
            _log_print(f"Avertissement : VID/PID USB de {path} ne correspond pas exactement à {VID}:{PID} ; écriture refusée.")
            return False
        try:
            subprocess.run(["sudo", "tee", str(authorized)], input=value, text=True,
                           check=True, stdout=subprocess.DEVNULL, timeout=5)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
            _log_print(f"Avertissement : écriture authorized USB impossible : {exc}")
            return False
        if value == "0\n":
            time.sleep(2)
    return True


def _remember_hailo_path(path):
    """Persist the matched sysfs device name for a later recovery attempt."""
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(path + "\n", encoding="utf-8")
        try:
            STATE_FILE.chmod(0o600)
        except OSError:
            pass
        return True
    except OSError as exc:
        _log_print(f"Avertissement : impossible d’enregistrer le chemin USB Hailo : {exc}")
        return False


def hailo_usb_recovery():
    """Remember a present device or try to reset the last remembered path."""
    current_path = find_hailo()
    if current_path is not None:
        _remember_hailo_path(current_path)
        _log_print(f"Périphérique USB Hailo détecté à {current_path} ; chemin mémorisé.")
        return True

    try:
        remembered_path = STATE_FILE.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        remembered_path = ""
    except OSError as exc:
        _log_print(f"Avertissement : impossible de lire le chemin USB Hailo mémorisé : {exc}")
        return False

    if not remembered_path:
        _log_print("Périphérique USB Hailo absent et aucun chemin mémorisé. Branchez-le puis relancez le pilote.")
        return False
    # State files can be edited; only accept a single sysfs entry name.
    if Path(remembered_path).name != remembered_path or remembered_path in (".", ".."):
        _log_print("Avertissement : chemin USB Hailo mémorisé invalide ; réinitialisation ignorée.")
        return False

    _log_print(f"Périphérique USB Hailo absent ; tentative de réinitialisation de {remembered_path}.")
    reset_succeeded = reset_device(remembered_path)
    if not reset_succeeded:
        _log_print("Avertissement : réinitialisation USB Hailo impossible ; vérifiez le périphérique et les droits sudo.")
    time.sleep(5)
    current_path = find_hailo()
    if current_path is not None:
        _remember_hailo_path(current_path)
        _log_print(f"Récupération USB Hailo réussie : périphérique détecté à {current_path}.")
        return True

    _log_print("Le périphérique USB Hailo reste absent après la tentative de récupération.")
    return False


# --- Journalisation centralisée ---
# FORCE_COLOR enables ANSI output for redirected streams; NO_COLOR always wins.
_LOG_COMPONENTS = {
    "MOTOR": ("motor",),
    "PTZ": ("ptz", "zoom", "pan", "tilt", "reset"),
    "V4L2": ("v4l2", "camera_device", "list_camera", "capture"),
    "USB": ("usb", "hailo", "nvidia", "radeon", "cuda", "opencl", "object_detector"),
    "AI": ("ai", "detect", "tracking", "yunet", "backend"),
    "UI": ("tray", "settings", "preview", "gtk", "manual"),
}


class ColorFormatter(logging.Formatter):
    """Compact console formatter with level-specific ANSI colors."""
    COLORS = {
        logging.DEBUG: "\033[36m",      # cyan
        logging.INFO: "\033[32m",       # green
        logging.WARNING: "\033[33m",    # yellow
        logging.ERROR: "\033[31m",      # red
        logging.CRITICAL: "\033[1;41;97m",  # bold white on red
    }
    RESET = "\033[0m"

    def __init__(self, use_color: bool = False) -> None:
        super().__init__(datefmt="%H:%M:%S")
        self.use_color = use_color

    def format(self, record: logging.LogRecord) -> str:
        timestamp = self.formatTime(record, self.datefmt)
        component = record.name.rsplit(".", 1)[-1][:5].upper()
        level = record.levelname[:4].upper()
        message = record.getMessage()
        prefix = f"{timestamp} {level:<4} {component:<5} "
        width = max(40, shutil.get_terminal_size(fallback=(100, 24)).columns)
        wrapped = _wrap_log_message(message, max(20, width - len(prefix)))
        rendered = "\n".join(
            (prefix if index == 0 else " " * len(prefix)) + line
            for index, line in enumerate(wrapped)
        )
        if self.use_color:
            color = self.COLORS.get(record.levelno, "")
            return f"{color}{rendered}{self.RESET}"
        return rendered


def _wrap_log_message(message: str, width: int) -> list[str]:
    """Wrap log text, preferring readable sentence separators at line breaks."""
    width = max(1, int(width))
    output = []
    separators = (" ; ", " : ", ", ")
    for paragraph in str(message).splitlines() or [""]:
        remaining = paragraph.strip()
        if not remaining:
            output.append("")
            continue
        while len(remaining) > width:
            limit = width
            breaks = []
            for separator in separators:
                position = remaining.rfind(separator, 0, limit + 1)
                if position > 0:
                    # Keep punctuation at the end of the preceding line.
                    end = position + (2 if separator in (" ; ", " : ") else 1)
                    breaks.append((end, position + len(separator)))
            if breaks:
                end, consumed = max(breaks)
                line = remaining[:end].rstrip()
                remaining = remaining[consumed:].lstrip()
            else:
                split = remaining.rfind(" ", 0, limit + 1)
                if split <= 0:
                    split = limit
                line, remaining = remaining[:split].rstrip(), remaining[split:].lstrip()
            output.append(line)
        output.append(remaining)
    return output


def _setup_logging() -> logging.Logger:
    """Configure console logging once; optional file logs remain ANSI-free."""
    logger = logging.getLogger("CAM")
    logger.setLevel(getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO))
    logger.propagate = False
    if not logger.handlers:
        stream = sys.stderr
        no_color = "NO_COLOR" in os.environ
        force_color = "FORCE_COLOR" in os.environ
        is_tty = bool(getattr(stream, "isatty", lambda: False)())
        console = logging.StreamHandler(stream)
        console.setFormatter(ColorFormatter(use_color=(not no_color and (is_tty or force_color))))
        logger.addHandler(console)
        log_path = os.environ.get("CAMERA_DRIVER_LOG_FILE")
        if log_path:
            path = Path(log_path).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = logging.handlers.RotatingFileHandler(
                path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
            file_handler.setFormatter(ColorFormatter(use_color=False))
            logger.addHandler(file_handler)
    return logger


_LOGGER = _setup_logging()


def _component_for_caller() -> str:
    """Choose a terse component from the calling function's name."""
    import inspect
    frame = inspect.currentframe()
    try:
        caller = frame.f_back.f_back if frame and frame.f_back else None
        name = caller.f_code.co_name.lower() if caller else ""
        for component, tokens in _LOG_COMPONENTS.items():
            if any(token in name for token in tokens):
                return component
        return "CAM"
    finally:
        del frame


def _log_print(*values: object, sep: str = " ", end: str = "\n",
               file=None, flush: bool = False) -> None:
    """Compatibility bridge: route legacy print sites through component logging."""
    del flush  # logging handlers flush each record as required
    message = sep.join(str(value) for value in values)
    if end and end != "\n":
        message += end
    stripped = message.lstrip()
    upper = stripped.upper()
    if any(marker in upper[:36] for marker in ("[AVERTISSEMENT]", "ATTENTION :", "ATTENTION:")):
        level = logging.WARNING
        message = message.replace("[AVERTISSEMENT]", "", 1).lstrip()
    elif upper.startswith(("[ERREUR]", "ERREUR :", "ERREUR:", "ÉCHEC :", "ÉCHEC:")):
        level = logging.ERROR
        message = message.replace("[ERREUR]", "", 1).lstrip()
    elif file is sys.stderr:
        level = logging.ERROR if upper.startswith(("ERREUR", "ÉCHEC", "FATAL")) else logging.WARNING
    else:
        level = logging.INFO
    # Eliminate former severity tags so the severity field is authoritative.
    for legacy in ("[INFO]", "[WARN]", "[WARNING]"):
        message = message.replace(legacy, "", 1).lstrip()
    logger = logging.getLogger(f"CAM.{_component_for_caller()}")
    logger.log(level, message.rstrip("\n"))


APT_PACKAGES = {
    "module Python cv2 (OpenCV)": "python3-opencv",
    "cv2.FaceDetectorYN (OpenCV récent avec YuNet)": "python3-opencv",
    "module Python numpy": "python3-numpy",
    "v4l2-ctl (v4l-utils)": "v4l-utils",
    "ffmpeg": "ffmpeg",
    "curl (téléchargement du modèle YuNet)": "curl",
    "module Python Pillow (PIL)": "python3-pil",
    "module Python pystray": "python3-pystray",
    "module Python PyGObject (gi)": "python3-gi",
    "GTK 4 introspection data": "gir1.2-gtk-4.0",
}

# External UI translations live beside this script (safe for NixOS deployments).
LANGUAGE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "camera_driver.lng")
CURRENT_LANGUAGE = "en"
_TRANSLATIONS = {}

def load_translations():
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read(LANGUAGE_PATH, encoding="utf-8")
        return {lang: dict(parser.items(lang)) for lang in ("en", "fr") if parser.has_section(lang)}
    except (OSError, configparser.Error):
        return {}

def tr(key, **kwargs):
    """Translate a UI key, falling back to English and then the key itself."""
    text = _TRANSLATIONS.get(CURRENT_LANGUAGE, {}).get(
        key, _TRANSLATIONS.get("en", {}).get(key, key))
    try:
        return text.format(**kwargs)
    except (KeyError, ValueError):
        return text

_TRANSLATIONS = load_translations()
_AI_TRANSLATIONS = {
    "en": {
        "ai_mode_off": "Disabled",
        "ai_mode_auto": "Auto — detect all object types",
        "ai_section": "AI detection",
        "tracking_section": "Tracking",
        "options_section": "Video stream",
        "image_control_section": "Image controls",
        "service_section": "Follow-Me service",
        "install_service_button": "Install service",
        "uninstall_service_button": "Uninstall service",
        "service_installed": "Follow-Me service installed and started.",
        "service_uninstalled": "Follow-Me service removed.",
        "service_error": "Could not update the Follow-Me service: {error}",
        "zoom_enabled": "Automatic zoom",
        "target_confidence": "Last detected: {label} — confidence {score:.1f}%",
        "manual_detect": "Detect",
        "manual_invert_up_down": "Invert up/down",
        "manual_invert_left_right": "Invert left/right",
        "manual_invert_video": "Flip video vertically",
        "manual_rotate_video_180": "Rotate video 180°",
        "detection_none": "No object detected",
        "detection_unavailable": "Detection unavailable: {error}",
        "camera_device": "Camera device",
        "ai_backend": "AI accelerator",
        "ai_backend_auto": "Automatic (recommended)",
        "ai_backend_hailo": "Hailo",
        "ai_backend_nvidia": "NVIDIA CUDA",
        "ai_backend_radeon": "AMD Radeon (OpenCL)",
        "ai_backend_cpu": "CPU fallback",
        "settings_saved": "Settings saved",
        "settings_title": "Options and controls",
        "options_tab": "Options",
        "manual_tab": "Manual controls",
        "system_tab": "System",
        "video_tab": "Video",
        "tracking_tab": "Suivi",
        "ptz_tab": "Contrôle PTZ",
        "ai_tab": "IA / Détecteurs",
        "direction_tooltip": "Maintenir pour déplacer {direction}",
        "settings_menu": "Options and controls",
        "manual_menu": "Options and controls",
        "reset_menu": "Reset camera",
        "reset_camera": "Reset camera",
    },
    "fr": {
        "ai_mode_off": "Désactivé",
        "ai_mode_auto": "Auto — détecter tous les types d’objets",
        "ai_section": "Détection IA",
        "tracking_section": "Suivi",
        "options_section": "Flux vidéo",
        "image_control_section": "Contrôle de l'image",
        "service_section": "Service Follow-Me",
        "install_service_button": "Installer le service",
        "uninstall_service_button": "Désinstaller le service",
        "service_installed": "Service Follow-Me installé et démarré.",
        "service_uninstalled": "Service Follow-Me supprimé.",
        "service_error": "Impossible de modifier le service Follow-Me : {error}",
        "zoom_enabled": "Zoom automatique",
        "target_confidence": "Dernier objet détecté : {label} — confiance {score:.1f}%",
        "manual_detect": "Détection",
        "manual_invert_up_down": "Inverser haut/bas",
        "manual_invert_left_right": "Inverser gauche/droite",
        "manual_invert_video": "Inverser la vidéo (verticalement)",
        "manual_rotate_video_180": "Rotation vidéo 180°",
        "detection_none": "Aucun objet détecté",
        "detection_unavailable": "Détection indisponible : {error}",
        "camera_device": "Caméra",
        "ai_backend": "Processeur IA",
        "ai_backend_auto": "Automatique (recommandé)",
        "ai_backend_hailo": "Hailo",
        "ai_backend_nvidia": "NVIDIA CUDA",
        "ai_backend_radeon": "AMD Radeon (OpenCL)",
        "ai_backend_cpu": "Processeur",
        "settings_saved": "Paramètres enregistrés",
        "settings_title": "Options et contrôles",
        "options_tab": "Options",
        "manual_tab": "Contrôles manuels",
        "system_tab": "Système",
        "video_tab": "Vidéo",
        "tracking_tab": "Suivi",
        "ptz_tab": "Contrôle PTZ",
        "ai_tab": "IA / Détecteurs",
        "direction_tooltip": "Maintenir pour déplacer {direction}",
        "settings_menu": "Options et contrôles",
        "manual_menu": "Options et contrôles",
        "reset_menu": "Reset caméra",
        "reset_camera": "Reset caméra",
    },
}
for _lang, _entries in _AI_TRANSLATIONS.items():
    _TRANSLATIONS.setdefault(_lang, {}).update(_entries)

# Dernière image d’aperçu (consommée uniquement sur le thread GTK principal).
PREVIEW_QUEUE = queue.Queue(maxsize=1)


def _configure_amd_opencl_device():
    """Select the discovered AMD OpenCL GPU before OpenCV initializes OpenCL."""
    platforms = []
    try:
        import pyopencl as _cl
        for platform in _cl.get_platforms():
            for device in platform.get_devices(device_type=_cl.device_type.GPU):
                platform_name = str(platform.name).strip()
                device_name = str(device.name).strip()
                if platform_name and device_name and any(
                        token in (platform_name + " " + device_name).lower()
                        for token in ("amd", "advanced micro devices", "radeon")):
                    platforms.append((platform_name, device_name))
    except Exception:
        # pyopencl is optional; use clinfo where available.
        pass

    if not platforms and shutil.which("clinfo"):
        try:
            result = subprocess.run(
                ["clinfo", "-l"], capture_output=True, text=True,
                timeout=5, check=False)
            current_platform = ""
            for line in result.stdout.splitlines():
                platform_match = re.match(r"\s*Platform #\d+:\s*(.+?)\s*$", line)
                if platform_match:
                    current_platform = platform_match.group(1)
                    continue
                device_match = re.match(r"\s*-- Device #\d+:\s*(.+?)\s*$", line)
                if device_match and current_platform and any(
                        token in (current_platform + " " + device_match.group(1)).lower()
                        for token in ("amd", "advanced micro devices", "radeon")):
                    platforms.append((current_platform, device_match.group(1)))
        except (OSError, subprocess.SubprocessError):
            pass

    # Prefer a concrete device name so systems with several GPUs select Radeon.
    if platforms:
        platform_name, device_name = platforms[0]
        selector = f"{platform_name}:GPU:{device_name}"
        os.environ["OPENCV_OPENCL_DEVICE"] = selector
        _LOGGER.info("OpenCL AMD/Radeon détecté (%s / %s) ; sélection OpenCV activée.",
                     platform_name, device_name)
        return

    # Do not leave a stale selector in place: it can make OpenCV request an
    # unavailable platform (for example the literal platform name "AMD").
    os.environ.pop("OPENCV_OPENCL_DEVICE", None)
    # Absence of a named Radeon OpenCL platform is normal on many hosts and
    # this probe runs at import time, even when object detection is disabled.
    # Keep the low-noise discovery detail; an explicitly requested Radeon
    # backend still reports its failure through create_object_detector's
    # normal backend diagnostics (including automatic-fallback details).
    _LOGGER.debug(
        "Aucune plateforme OpenCL AMD/Radeon nommée détectée ; OpenCV choisira automatiquement. "
        "Si Radeon est requis, vérifiez l'ICD (mesa-opencl-icd, rocm-opencl-runtime ou ocl-icd).")


def draw_caption_banner(frame_bgr, text, height=40, size=19, color_rgb=(255, 255, 255),
                       background_bgr=(30, 30, 30), padding=10, y_offset=0):
    """Render a vertically centered, clipped Unicode caption in a banner."""
    if frame_bgr is None or frame_bgr.ndim < 2 or frame_bgr.size == 0:
        return frame_bgr
    frame_height, frame_width = frame_bgr.shape[:2]
    y_offset = min(max(0, int(y_offset)), frame_height - 1)
    band_height = min(max(1, int(height)), frame_height - y_offset)
    # Keep a dedicated copied ROI; convert BGR->RGB for PIL and write the whole
    # ROI back as BGR so no stale/cropped pixels are left behind.
    roi_bgr = frame_bgr[y_offset:y_offset + band_height, :].copy()
    roi_bgr[...] = tuple(map(int, background_bgr))

    if Image is not None and ImageDraw is not None and ImageFont is not None and np is not None:
        global _UNICODE_FONT_PATH, _UNICODE_FONT_PATH_SEARCHED
        try:
            if not _UNICODE_FONT_PATH_SEARCHED:
                font_paths = [
                    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
                    "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
                    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
                ]
                for pattern in (
                    "/usr/share/fonts/truetype/noto/*Sans*Regular*.ttf",
                    "/usr/share/fonts/opentype/noto/*Sans*Regular*.otf",
                ):
                    font_paths.extend(glob.glob(pattern))
                _UNICODE_FONT_PATH = next(
                    (path for path in font_paths if os.path.isfile(path)), None
                )
                _UNICODE_FONT_PATH_SEARCHED = True
            if _UNICODE_FONT_PATH:
                font = _UNICODE_FONT_CACHE.get(size)
                if font is None:
                    font = ImageFont.truetype(_UNICODE_FONT_PATH, size)
                    _UNICODE_FONT_CACHE[size] = font
                rgb_image = Image.fromarray(roi_bgr[:, :, ::-1].copy())
                drawer = ImageDraw.Draw(rgb_image)
                available_width = max(0, frame_width - 2 * int(padding))
                rendered = str(text)
                bbox = drawer.textbbox((0, 0), rendered, font=font)
                while rendered and bbox[2] - bbox[0] > available_width:
                    rendered = rendered[:-1]
                    candidate = rendered.rstrip() + "…" if rendered else "…"
                    candidate_bbox = drawer.textbbox((0, 0), candidate, font=font)
                    if candidate_bbox[2] - candidate_bbox[0] <= available_width:
                        rendered, bbox = candidate, candidate_bbox
                        break
                    bbox = drawer.textbbox((0, 0), rendered, font=font)
                if not rendered and str(text):
                    rendered = "…"
                    bbox = drawer.textbbox((0, 0), rendered, font=font)
                if bbox[2] - bbox[0] > available_width:
                    rendered = ""
                if rendered:
                    glyph_height = bbox[3] - bbox[1]
                    x = int(padding) - bbox[0]
                    y = (band_height - glyph_height) // 2 - bbox[1]
                    drawer.text((x, y), rendered, font=font, fill=tuple(color_rgb))
                frame_bgr[y_offset:y_offset + band_height, :] = np.asarray(rgb_image)[:, :, ::-1]
                return frame_bgr
        except (OSError, ValueError, TypeError):
            pass

    # OpenCV fallback: use an ASCII-safe string and fit it inside the banner.
    fallback_text = unicodedata.normalize("NFKD", str(text))
    fallback_text = fallback_text.encode("ascii", "ignore").decode("ascii")
    if cv2 is not None and fallback_text:
        scale = max(0.1, float(size) / 30.0)
        while fallback_text and cv2.getTextSize(
                fallback_text, cv2.FONT_HERSHEY_SIMPLEX, scale, 1)[0][0] > max(0, frame_width - 2 * padding):
            fallback_text = fallback_text[:-1]
        text_size, baseline = cv2.getTextSize(
            fallback_text, cv2.FONT_HERSHEY_SIMPLEX, scale, 1
        ) if fallback_text else ((0, 0), 0)
        y = max(text_size[1], (band_height + text_size[1] - baseline) // 2)
        cv2.putText(roi_bgr, fallback_text, (padding, y), cv2.FONT_HERSHEY_SIMPLEX,
                    scale, tuple(reversed(tuple(color_rgb))), 1, cv2.LINE_AA)
    frame_bgr[y_offset:y_offset + band_height, :] = roi_bgr
    return frame_bgr


def draw_unicode_text(frame_bgr, text, org, size, color_rgb):
    """Draw text on a BGR frame, using a Unicode-capable PIL font when available."""
    global _UNICODE_FONT_PATH, _UNICODE_FONT_PATH_SEARCHED
    if Image is not None and ImageDraw is not None and ImageFont is not None and np is not None:
        try:
            if not _UNICODE_FONT_PATH_SEARCHED:
                font_paths = [
                    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
                    "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
                    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
                ]
                for pattern in (
                    "/usr/share/fonts/truetype/noto/*Sans*Regular*.ttf",
                    "/usr/share/fonts/opentype/noto/*Sans*Regular*.otf",
                ):
                    font_paths.extend(glob.glob(pattern))
                _UNICODE_FONT_PATH = next(
                    (path for path in font_paths if os.path.isfile(path)), None
                )
                _UNICODE_FONT_PATH_SEARCHED = True
            if _UNICODE_FONT_PATH:
                font = _UNICODE_FONT_CACHE.get(size)
                if font is None:
                    font = ImageFont.truetype(_UNICODE_FONT_PATH, size)
                    _UNICODE_FONT_CACHE[size] = font
                rgb_image = Image.fromarray(frame_bgr[:, :, ::-1].copy())
                ImageDraw.Draw(rgb_image).text(
                    org, str(text), font=font, fill=tuple(color_rgb)
                )
                frame_bgr[...] = np.asarray(rgb_image)[:, :, ::-1]
                return frame_bgr
        except (OSError, ValueError, TypeError):
            # If the installed font or PIL renderer is unusable, retain a safe fallback.
            pass

    # OpenCV's Hershey fonts are ASCII-only; normalize accents for the fallback.
    fallback_text = unicodedata.normalize("NFKD", str(text))
    fallback_text = fallback_text.encode("ascii", "ignore").decode("ascii")
    cv2.putText(
        frame_bgr, fallback_text, tuple(map(int, org)),
        cv2.FONT_HERSHEY_SIMPLEX, max(0.1, float(size) / 30.0),
        tuple(reversed(tuple(color_rgb))), 1, cv2.LINE_AA,
    )
    return frame_bgr


# Linux videodev2.h
VIDIOC_QUERYCTRL = 0xC0445624
VIDIOC_G_CTRL = 0xC008561B
VIDIOC_S_CTRL = 0xC008561C

PAN_REL = 0x009A0904
TILT_REL = 0x009A0905
PAN_RESET = 0x009A0906
TILT_RESET = 0x009A0907
PAN_ABS = 0x009A0908
TILT_ABS = 0x009A0909
ZOOM_ABS = 0x009A090D

FLAG_DISABLED = 0x0001
FLAG_READ_ONLY = 0x0004
FLAG_INACTIVE = 0x0010
FLAG_WRITE_ONLY = 0x0040

MODEL_NAME = "face_detection_yunet_2023mar.onnx"
MODEL_URL = "https://huggingface.co/opencv/face_detection_yunet/resolve/main/face_detection_yunet_2023mar.onnx"
DEFAULT_MODEL = os.environ.get(
    "FOLLOW_ME_FACE_MODEL",
    os.path.join(os.path.expanduser("~/.cache/follow_me/models"), MODEL_NAME),
)

# YOLOv8n COCO model compiled for Hailo-10H with on-device NMS.
OBJECT_MODEL_NAME = "yolov8n-hailo10h.hef"
OBJECT_MODEL_URL = (
    "https://hailo-model-zoo.s3.eu-west-2.amazonaws.com/"
    "ModelZoo/Compiled/v5.3.0/hailo10h/yolov8n.hef"
)
DEFAULT_OBJECT_MODEL = os.environ.get(
    "FOLLOW_ME_OBJECT_MODEL",
    os.path.join(os.path.expanduser("~/.cache/follow_me/models"), OBJECT_MODEL_NAME),
)
COCO_LABELS = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck",
    "boat", "traffic light", "fire hydrant", "stop sign", "parking meter", "bench",
    "bird", "cat", "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra",
    "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove",
    "skateboard", "surfboard", "tennis racket", "bottle", "wine glass", "cup", "fork",
    "knife", "spoon", "bowl", "banana", "apple", "sandwich", "orange", "broccoli",
    "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch", "potted plant",
    "bed", "dining table", "toilet", "tv", "laptop", "mouse", "remote", "keyboard",
    "cell phone", "microwave", "oven", "toaster", "sink", "refrigerator", "book",
    "clock", "vase", "scissors", "teddy bear", "hair drier", "toothbrush",
)


def download_file(url, destination, min_size=100_000):
    """Download atomically via curl/wget or urllib and reject empty/truncated files."""
    destination = os.path.expanduser(destination)
    part_path = destination + ".part"
    os.makedirs(os.path.dirname(os.path.abspath(destination)), exist_ok=True)
    try:
        if os.path.exists(part_path):
            os.remove(part_path)
        curl = shutil.which("curl")
        wget = shutil.which("wget")
        if curl:
            result = subprocess.run(
                [curl, "-L", "--fail", "--silent", "--show-error", "-o", part_path, url],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=300,
            )
            if result.returncode:
                raise RuntimeError(result.stderr.strip() or "curl failed")
        elif wget:
            result = subprocess.run(
                [wget, "-O", part_path, url], stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, timeout=300,
            )
            if result.returncode:
                raise RuntimeError(result.stderr.strip() or "wget failed")
        else:
            import urllib.request
            urllib.request.urlretrieve(url, part_path)
        if not os.path.isfile(part_path) or os.path.getsize(part_path) < min_size:
            raise RuntimeError("downloaded file is missing or unexpectedly small")
        os.replace(part_path, destination)
        return destination
    finally:
        try:
            if os.path.exists(part_path):
                os.remove(part_path)
        except OSError:
            pass


# Cache uniquement le résultat de la sonde de disponibilité (pas le VDevice du
# détecteur) : un détecteur peut donc être recréé après close().
_HAILO_PROBE_LOCK = threading.Lock()
_HAILO_STDERR_LOCK = threading.Lock()
_HAILO_AVAILABILITY = None
_HAILO_AVAILABILITY_ERROR = None
_HAILO_AVAILABILITY_CHECKED_AT = 0.0
_HAILO_PROBE_TTL = 5.0
_HAILO_RETRY_LOCK = threading.Lock()
_HAILO_RETRY_THREAD = None


@contextlib.contextmanager
def _suppress_hailo_stderr():
    """Masque également les écritures C vers fd 2 pendant le code HailoRT."""
    with _HAILO_STDERR_LOCK:
        saved_stderr = None
        null_fd = None
        try:
            saved_stderr = os.dup(2)
            null_fd = os.open(os.devnull, os.O_WRONLY)
            os.dup2(null_fd, 2)
            yield
        finally:
            if saved_stderr is not None:
                try:
                    os.dup2(saved_stderr, 2)
                finally:
                    os.close(saved_stderr)
            if null_fd is not None:
                os.close(null_fd)


def _schedule_hailo_probe_retry():
    """Refresh a negative Hailo probe off the inference/UI thread."""
    global _HAILO_RETRY_THREAD
    with _HAILO_RETRY_LOCK:
        if _HAILO_RETRY_THREAD is not None and _HAILO_RETRY_THREAD.is_alive():
            return

        def retry():
            global _HAILO_AVAILABILITY_CHECKED_AT
            try:
                # Small waits let USB enumeration/firmware loading finish after
                # a hot-plug before VDevice is tried again.
                for delay in (1.0, 2.0, 4.0):
                    time.sleep(delay)
                    with _HAILO_PROBE_LOCK:
                        _HAILO_AVAILABILITY_CHECKED_AT = 0.0
                    available, _ = hailo_availability(force=True)
                    if available:
                        return
            finally:
                with _HAILO_RETRY_LOCK:
                    _HAILO_RETRY_THREAD = None

        _HAILO_RETRY_THREAD = threading.Thread(
            target=retry, name="hailo-hotplug-probe", daemon=True)
        _HAILO_RETRY_THREAD.start()


def hailo_availability(force=False):
    """Return short-lived cached HailoRT availability for hot-plug support."""
    global _HAILO_AVAILABILITY, _HAILO_AVAILABILITY_ERROR, _HAILO_AVAILABILITY_CHECKED_AT
    with _HAILO_PROBE_LOCK:
        # If currently absent, probe on a worker and return immediately: a cold
        # USB firmware init must never stall camera capture/UI for several secs.
        if _HAILO_AVAILABILITY is not True:
            _schedule_hailo_probe_retry()
        # Avoid probing USB on every UI refresh/frame while rechecking regularly
        # so connect/disconnect is noticed without restarting the application.
        if (not force and _HAILO_AVAILABILITY is not None
                and time.monotonic() - _HAILO_AVAILABILITY_CHECKED_AT < _HAILO_PROBE_TTL):
            return _HAILO_AVAILABILITY, _HAILO_AVAILABILITY_ERROR
        try:
            # Hailo-10H USB devices need not expose a /dev/hailo* node;
            # VDevice is the authoritative runtime/permissions availability probe.
            with _suppress_hailo_stderr():
                from hailo_platform import VDevice
                device = VDevice()
                try:
                    pass  # La création du VDevice constitue la sonde matérielle.
                finally:
                    device.release()
            _HAILO_AVAILABILITY = True
            _HAILO_AVAILABILITY_ERROR = None
            _HAILO_AVAILABILITY_CHECKED_AT = time.monotonic()
        except Exception as exc:
            # Ne pas mémoriser négativement : un branchement ultérieur doit
            # rendre le backend Hailo disponible sans redémarrer l'application.
            _HAILO_AVAILABILITY = False
            _HAILO_AVAILABILITY_ERROR = f"Hailo indisponible : {exc}"
            _HAILO_AVAILABILITY_CHECKED_AT = time.monotonic()
        return _HAILO_AVAILABILITY, _HAILO_AVAILABILITY_ERROR


class HailoObjectDetector:
    """HailoRT detector for YOLOv8n HEF (COCO, Hailo NMS output)."""

    def __init__(self, hef_path=DEFAULT_OBJECT_MODEL, confidence=0.35):
        available, reason = hailo_availability()
        if not available:
            raise RuntimeError(reason or "Hailo indisponible")
        self.hef_path = os.path.expanduser(hef_path)
        self.confidence = float(confidence)
        if not os.path.isfile(self.hef_path) or os.path.getsize(self.hef_path) < 100_000:
            if os.path.exists(self.hef_path) and not os.access(self.hef_path, os.W_OK):
                # If a HEF is explicitly requested, report it rather than
                # silently substituting a different model/path.
                if os.path.abspath(self.hef_path) != os.path.abspath(DEFAULT_OBJECT_MODEL):
                    raise RuntimeError(
                        f"HEF absent/invalide et non inscriptible : {self.hef_path}. "
                        "Utilisez un chemin de modèle accessible en écriture."
                    )
                self.hef_path = os.path.join(
                    os.path.expanduser("~/.cache/follow_me/models"), OBJECT_MODEL_NAME
                )
            os.makedirs(os.path.dirname(os.path.abspath(self.hef_path)), exist_ok=True)
            _log_print(f"Téléchargement du HEF YOLOv8n Hailo-10H : {self.hef_path}")
            download_file(OBJECT_MODEL_URL, self.hef_path)

        self.backend = "hailo"
        self.device = None
        self.model = None
        self.configured = None
        self.bindings = None
        try:
            with _suppress_hailo_stderr():
                from hailo_platform import VDevice
                self.device = VDevice()
                self.model = self.device.create_infer_model(self.hef_path)
                self.model.set_batch_size(1)
                self.configured = self.model.configure()
                # Bind output storage when creating the request. This is required
                # for Hailo NMS outputs in HailoRT 5.3 (the generated output shape
                # is flattened, but get_buffer(tf_format=False) decodes NMS records).
                import numpy as _np
                output_info = self.model.output()
                output_dtype = (
                    _np.float32 if str(output_info.format.type).endswith("FLOAT32")
                    else _np.uint8
                )
                self.output_buffer = _np.empty(tuple(output_info.shape), dtype=output_dtype)
                self.bindings = self.configured.create_bindings(
                    output_buffers={output_info.name: self.output_buffer}
                )
                shape = self.model.input().shape
                # HailoRT input shape is normally NHWC: (1, height, width, channels).
                if len(shape) == 4:
                    self.input_height, self.input_width = int(shape[1]), int(shape[2])
                elif len(shape) == 3:
                    self.input_height, self.input_width = int(shape[0]), int(shape[1])
                else:
                    raise RuntimeError(f"Unsupported HEF input shape: {shape}")
        except Exception:
            with _suppress_hailo_stderr():
                self.close()
            raise

    @staticmethod
    def _as_detections(output, confidence):
        """Normalize common Hailo NMS tensor layouts to (class, score, box)."""
        import numpy as _np
        arr = _np.asarray(output)
        arr = _np.squeeze(arr)
        found = []
        if arr.ndim == 1 and arr.size >= 6:
            arr = arr.reshape(1, -1)
        # Flat NMS records: [ymin, xmin, ymax, xmax, score, class_id].
        if arr.ndim == 2 and arr.shape[-1] >= 6:
            for row in arr:
                ymin, xmin, ymax, xmax, score, class_id = map(float, row[:6])
                if 0 <= int(class_id) < len(COCO_LABELS) and score >= confidence:
                    found.append((int(class_id), score, (xmin, ymin, xmax, ymax)))
        # Per-class output commonly has shape [80, detections, 5], with
        # each record [ymin, xmin, ymax, xmax, score].
        elif arr.ndim == 3 and arr.shape[0] == len(COCO_LABELS) and arr.shape[-1] >= 5:
            for class_id, class_rows in enumerate(arr):
                for row in class_rows:
                    ymin, xmin, ymax, xmax, score = map(float, row[:5])
                    if score >= confidence and (xmax > xmin and ymax > ymin):
                        found.append((class_id, score, (xmin, ymin, xmax, ymax)))
        elif arr.ndim == 2 and arr.shape[-1] == 5:
            # Per-class outputs may be returned one class at a time.
            for row in arr:
                ymin, xmin, ymax, xmax, score = map(float, row[:5])
                if score >= confidence and xmax > xmin and ymax > ymin:
                    found.append((0, score, (xmin, ymin, xmax, ymax)))
        return found

    def detect(self, frame):
        """Infer on a BGR image; return boxes in input-frame pixel coordinates."""
        import cv2 as _cv2
        import numpy as _np
        height, width = frame.shape[:2]
        resized = _cv2.resize(frame, (self.input_width, self.input_height))
        rgb = _cv2.cvtColor(resized, _cv2.COLOR_BGR2RGB)
        self.bindings.input().set_buffer(_np.ascontiguousarray(rgb))
        # HailoRT 5.3 requires the synchronous inference timeout (milliseconds).
        # Keep it high enough for first-run Hailo-10H model initialization.
        self.configured.run([self.bindings], timeout=10_000)
        outputs = self.bindings.output().get_buffer(tf_format=False)
        # InferModel currently exposes one NMS output for this model. Accommodate
        # dictionary/list return shapes across HailoRT releases as well.
        if isinstance(outputs, dict):
            output_values = list(outputs.values())
        elif isinstance(outputs, (list, tuple)):
            output_values = list(outputs)
        else:
            output_values = [outputs]
        detections = []
        decoded = []
        # HAILO_NMS_BY_CLASS returns a list indexed by class ID. Each row is
        # [ymin, xmin, ymax, xmax, score]; preserve the list index as the class.
        if isinstance(outputs, list) and len(outputs) == len(COCO_LABELS):
            for class_id, class_rows in enumerate(outputs):
                rows = _np.asarray(class_rows)
                if rows.size == 0:
                    continue
                rows = rows.reshape(-1, rows.shape[-1])
                for row in rows:
                    ymin, xmin, ymax, xmax, score = map(float, row[:5])
                    if score >= self.confidence and xmax > xmin and ymax > ymin:
                        decoded.append((class_id, score, (xmin, ymin, xmax, ymax)))
        else:
            for output in output_values:
                decoded.extend(self._as_detections(output, self.confidence))

        for class_id, score, box in decoded:
            xmin, ymin, xmax, ymax = box
            # Model-zoo NMS boxes are normalized [0,1]. Some HailoRT builds
            # expose pixel coordinates instead, so scale both representations.
            if max(abs(xmin), abs(ymin), abs(xmax), abs(ymax)) <= 2.0:
                xmin, xmax = xmin * width, xmax * width
                ymin, ymax = ymin * height, ymax * height
            else:
                xmin *= width / self.input_width
                xmax *= width / self.input_width
                ymin *= height / self.input_height
                ymax *= height / self.input_height
            xmin, xmax = sorted((max(0.0, min(width, xmin)), max(0.0, min(width, xmax))))
            ymin, ymax = sorted((max(0.0, min(height, ymin)), max(0.0, min(height, ymax))))
            if xmax > xmin and ymax > ymin:
                detections.append({
                    "class_id": class_id, "label": COCO_LABELS[class_id],
                    "score": score, "box": (xmin, ymin, xmax - xmin, ymax - ymin),
                })
        return detections

    def close(self):
        """Release the configured model and Hailo virtual device."""
        self.bindings = None
        if self.configured is not None:
            try:
                self.configured.__exit__(None, None, None)
            except (AttributeError, RuntimeError):
                pass
            self.configured = None
        if self.device is not None:
            try:
                self.device.release()
            except (AttributeError, RuntimeError):
                pass
            self.device = None



def download_model(model_path):
    """Télécharge le modèle YuNet dans un fichier temporaire, puis le valide."""
    part_path = model_path + ".part"
    downloader = shutil.which("curl") or shutil.which("wget")
    if downloader is None:
        # L'installation peut relancer ce script après avoir ajouté curl.
        offer_apt_install(["curl"])
        downloader = shutil.which("curl") or shutil.which("wget")

    try:
        os.makedirs(os.path.dirname(os.path.abspath(model_path)), exist_ok=True)
        if os.path.exists(part_path):
            os.remove(part_path)
        if downloader and os.path.basename(downloader) == "curl":
            command = [downloader, "-L", "--fail", "-o", part_path, MODEL_URL]
            result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, timeout=120)
            if result.returncode != 0:
                detail = result.stderr.strip() or f"code de sortie {result.returncode}"
                _log_print(f"Échec du téléchargement du modèle avec curl : {detail}", file=sys.stderr)
                return False
        elif downloader:
            command = [downloader, "-O", part_path, MODEL_URL]
            result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, timeout=120)
            if result.returncode != 0:
                detail = result.stderr.strip() or f"code de sortie {result.returncode}"
                _log_print(f"Échec du téléchargement du modèle avec wget : {detail}", file=sys.stderr)
                return False
        else:
            import urllib.request
            _log_print("curl et wget absents ; téléchargement du modèle via urllib.")
            urllib.request.urlretrieve(MODEL_URL, part_path)

        if not os.path.isfile(part_path) or os.path.getsize(part_path) <= 100_000:
            size = os.path.getsize(part_path) if os.path.isfile(part_path) else 0
            _log_print(f"Échec : modèle téléchargé incomplet ou trop petit ({size} octets).",
                  file=sys.stderr)
            return False
        os.replace(part_path, model_path)
        _log_print(f"Modèle YuNet téléchargé : {model_path}")
        return True
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        _log_print(f"Échec du téléchargement du modèle YuNet : {exc}", file=sys.stderr)
        return False
    finally:
        try:
            if os.path.exists(part_path):
                os.remove(part_path)
        except OSError:
            pass

DETECT_W = 320
DETECT_H = 240
MAX_W = 640
MAX_H = 480

SHELL_NIX = r"""{ pkgs ? import <nixpkgs> {} }:
let
  giPath = pkgs.lib.makeSearchPath "lib/girepository-1.0" ([
    pkgs.gtk4 pkgs.gtk3 pkgs.libayatana-appindicator pkgs.glib pkgs.pango
    pkgs.gdk-pixbuf pkgs.atk pkgs.harfbuzz pkgs.gobject-introspection
  ]);
in pkgs.mkShell {
  packages = [
    # Environment de secours portable : pas de compilation CUDA imposée.
    # Pour Hailo, NVIDIA ou l'OpenCL AMD utiliser le paquet système follow-me,
    # construit pour le matériel sélectionné.
    (pkgs.python3.withPackages (ps: [
      ps.opencv4 ps.numpy ps.pystray ps.pillow ps.pygobject3
    ]))
    pkgs.v4l-utils pkgs.gtk4 pkgs.gtk3 pkgs.libayatana-appindicator
    pkgs.gobject-introspection pkgs.ffmpeg
  ];
  LD_LIBRARY_PATH = pkgs.lib.makeLibraryPath (with pkgs; [
    stdenv.cc.cc.lib zlib libGL glib gtk4 gtk3 libayatana-appindicator dbus
    libxkbcommon fontconfig freetype libxcb libx11 libxext libxrender libxi
    libsm libice wayland
  ]) + ":/run/opengl-driver/lib";
  shellHook = ''
    export GI_TYPELIB_PATH="${giPath}''${GI_TYPELIB_PATH:+:$GI_TYPELIB_PATH}"
    export QT_QPA_PLATFORM=xcb
    unset QT_STYLE_OVERRIDE
  '';
}
"""

V4L2LOOPBACK_NIXOS_CONFIG = """\
# Configuration NixOS réutilisable : voir nixos/README.md.
# services.follow-me.virtualVideo configure le module pour le noyau sélectionné.
"""


def print_virtual_video_warning():
    """Bloc d'explication complet quand le loopback est absent."""
    _log_print(
        "\n"
        "============================================================\n"
        " AVERTISSEMENT — VirtualVideo indisponible\n"
        "============================================================\n"
        "Aucun périphérique v4l2loopback n'a été détecté.\n"
        "Le suivi continue normalement, mais le flux n'est PAS\n"
        "partagé avec les autres applications (VLC, Cheese,\n"
        "navigateur, Zoom…).\n\n"
        "Une seule application peut ouvrir la vraie caméra à la\n"
        "fois : tant que ce script la détient, les autres logiciels\n"
        "ne peuvent pas y accéder. Pour leur donner une copie du\n"
        "signal, le module kernel v4l2loopback doit être chargé.\n\n"
        "--- Configuration NixOS ---\n"
        f"{V4L2LOOPBACK_NIXOS_CONFIG}"
        "Vérifiez que v4l2loopback est disponible pour le noyau sélectionné.\n"
        "Activez l'option module puis reconstruisez et redémarrez le système.\n"
        "Un nœud précis peut être imposé avec --virtual-device.\n"
        "============================================================\n",
        file=sys.stderr,
    )


class AsyncObjectDetector(LifecycleMixin):
    """Run accelerator inference off the PTZ loop; drop stale queued frames."""

    def __init__(self, detector, auto_upgrade_hailo=False):
        self.detector = detector
        self.auto_upgrade_hailo = bool(auto_upgrade_hailo)
        self._last_hailo_upgrade_check = 0.0
        self._set_lifecycle(LifecycleState.STARTING)
        self.frames = queue.Queue(maxsize=1)
        self.lock = threading.Lock()
        self.detections = []
        self.completed_at = 0.0
        self.result_generation = 0
        self.error = None
        self.closed = threading.Event()
        self.stats_lock = threading.Lock()
        # Backends déjà testés puis en échec ; chaque backend ne sera tenté
        # qu'une seule fois avant d'arrêter proprement la détection.
        self._failed_backends = set()
        self.thread = threading.Thread(
            target=self._run, name="accelerated-object-detection", daemon=True
        )
        self.thread.start()
        self._set_lifecycle(LifecycleState.RUNNING)

    def submit(self, frame):
        if self.closed.is_set():
            return
        try:
            self.frames.put_nowait(frame.copy())
        except queue.Full:
            try:
                self.frames.get_nowait()
            except queue.Empty:
                pass
            try:
                self.frames.put_nowait(frame.copy())
            except queue.Full:
                pass

    def latest(self, max_age=0.75):
        with self.lock:
            detections = list(self.detections)
            completed_at = self.completed_at
            error = self.error
        if error is not None:
            raise RuntimeError(f"Détection IA en arrière-plan échouée : {error}") from error
        if not completed_at or time.monotonic() - completed_at > max_age:
            return []
        return detections

    def result_version(self):
        with self.lock:
            return self.result_generation

    def _run(self):
        while not self.closed.is_set():
            try:
                frame = self.frames.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                # YOLO/Hailo accepte déjà l'image capturée. Le débruitage non
                # local des couleurs coûtait beaucoup de CPU à chaque image.
                # En mode auto, basculer vers Hailo s'il vient d'être branché.
                if (self.auto_upgrade_hailo
                        and getattr(self.detector, "backend", None) != "hailo"
                        and time.monotonic() - self._last_hailo_upgrade_check >= _HAILO_PROBE_TTL):
                    self._last_hailo_upgrade_check = time.monotonic()
                    hailo_ok, _ = hailo_availability()
                    if hailo_ok:
                        hailo_detector = None
                        try:
                            hailo_detector = HailoObjectDetector(
                                confidence=getattr(self.detector, "confidence", 0.35))
                        except Exception as upgrade_error:
                            _log_print(
                                f"Hailo détecté mais non utilisable ; conservation de "
                                f"{_object_backend_label(getattr(self.detector, 'backend', 'cpu'))} : "
                                f"{upgrade_error}", file=sys.stderr)
                        if hailo_detector is not None:
                            self.detector.close()
                            self.detector = hailo_detector
                            self._failed_backends.discard("hailo")
                            _log_print("Hailo branché et prêt ; bascule du détecteur en cours.")
                detections = self.detector.detect(frame)
            except Exception as exc:
                failed_backend = getattr(self.detector, "backend", "cpu")
                self._failed_backends.add(failed_backend)
                _log_print(
                    f"[AVERTISSEMENT] Inférence {_object_backend_label(failed_backend)} "
                    f"en échec : {exc}.",
                    file=sys.stderr,
                )
                try:
                    self.detector.close()
                except Exception:
                    pass

                # Essayer chaque backend une seule fois, dans l'ordre de
                # préférence matériel. Ce chemin couvre aussi une insertion
                # Hailo après démarrage et le repli GPU -> CPU.
                replacement = None
                for fallback_backend in ("hailo", "nvidia", "radeon", "cpu"):
                    if fallback_backend in self._failed_backends:
                        continue
                    replacement = create_object_detector(
                        hef_path=getattr(self.detector, "hef_path", DEFAULT_OBJECT_MODEL),
                        confidence=getattr(self.detector, "confidence", 0.35),
                        backend=fallback_backend,
                        exclude_backends=tuple(self._failed_backends),
                    )
                    if replacement is not None:
                        break
                    self._failed_backends.add(fallback_backend)
                if replacement is not None:
                    self.detector = replacement
                    _log_print(
                        f"Repli IA actif : {_object_backend_label(getattr(replacement, 'backend', 'cpu'))}.")
                    try:
                        self.frames.put_nowait(frame)
                    except queue.Full:
                        pass
                    continue
                with self.lock:
                    self.error = exc
                self._set_lifecycle(LifecycleState.FAILED)
                self.closed.set()
                return
            with self.lock:
                self.detections = detections
                self.completed_at = time.monotonic()
                self.result_generation += 1

    def close(self):
        self._set_lifecycle(LifecycleState.STOPPING)
        self.closed.set()
        self.thread.join(timeout=12.0)
        if self.thread.is_alive():
            _log_print("[AVERTISSEMENT] Arrêt incomplet : thread d’inférence encore actif après 12 s ; détecteur non libéré.", file=sys.stderr)
            return False
        self.detector.close()
        self._set_lifecycle(LifecycleState.STOPPED)
        return True


class V4L2Control(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_uint32),
        ("value", ctypes.c_int32),
    ]


class V4L2QueryCtrl(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("name", ctypes.c_ubyte * 32),
        ("minimum", ctypes.c_int32),
        ("maximum", ctypes.c_int32),
        ("step", ctypes.c_int32),
        ("default_value", ctypes.c_int32),
        ("flags", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 2),
    ]


# ----------------------------------------------------------------------
# Portable dependency bootstrap
# ----------------------------------------------------------------------

def distro_ids():
    """Return os-release ID and ID_LIKE values, including Debian derivatives."""
    values = {}
    try:
        with open("/etc/os-release", encoding="utf-8") as stream:
            for line in stream:
                key, separator, value = line.partition("=")
                if separator and key.strip() in ("ID", "ID_LIKE"):
                    values[key.strip()] = value.strip().strip("\"'").lower()
    except OSError:
        pass
    ids = [values["ID"]] if values.get("ID") else []
    ids.extend(values.get("ID_LIKE", "").split())
    return tuple(dict.fromkeys(ids))


def distro_id():
    """Return the primary distribution ID from os-release."""
    ids = distro_ids()
    return ids[0] if ids else ""


def is_debian_like():
    """Identify Debian-family systems, including derivatives via ID_LIKE."""
    return bool(set(distro_ids()) & {"debian", "ubuntu"})


NVIDIA_OBJECT_MODEL_NAME = "yolov8n.onnx"
NVIDIA_OBJECT_MODEL_URL = "https://huggingface.co/Kalray/yolov8/resolve/main/yolov8n.onnx"
DEFAULT_NVIDIA_OBJECT_MODEL = os.environ.get(
    "FOLLOW_ME_NVIDIA_OBJECT_MODEL",
    os.path.join(os.path.expanduser("~/.cache/follow_me/models"), NVIDIA_OBJECT_MODEL_NAME),
)


def nvidia_cuda_available():
    """Return whether OpenCV DNN exposes CUDA and can see a CUDA device."""
    if (cv2 is None or not hasattr(cv2, "cuda") or not hasattr(cv2, "dnn")
            or not hasattr(cv2.dnn, "getAvailableTargets")):
        return False
    try:
        if int(cv2.cuda.getCudaEnabledDeviceCount()) <= 0:
            return False
        targets = cv2.dnn.getAvailableTargets(cv2.dnn.DNN_BACKEND_CUDA)
        return cv2.dnn.DNN_TARGET_CUDA in targets
    except (cv2.error, AttributeError, TypeError):
        return False


_RADEON_OPENCL_PROBE_CACHE = None


def radeon_opencl_unavailable_reason():
    """Return a cached, actionable explanation when Radeon OpenCL is unusable."""
    global _RADEON_OPENCL_PROBE_CACHE
    if _RADEON_OPENCL_PROBE_CACHE is None:
        _probe_radeon_opencl()
    available, reason = _RADEON_OPENCL_PROBE_CACHE
    return "" if available else reason


def _probe_radeon_opencl():
    """Probe AMD OpenCL/DNN support once, retaining a UI-ready failure reason."""
    global _RADEON_OPENCL_PROBE_CACHE
    try:
        if cv2 is None or not hasattr(cv2, "ocl") or not hasattr(cv2, "dnn"):
            result = (False, "OpenCV was built without OpenCL/DNN support.")
        else:
            # Select Radeon before OpenCV first queries/initializes its OpenCL device.
            _configure_amd_opencl_device()
            if not cv2.ocl.haveOpenCL():
                result = (False, "OpenCV reports no OpenCL device. On Mesa Rusticl, try RUSTICL_ENABLE=radeonsi.")
            else:
                device = cv2.ocl.Device.getDefault()
                vendor = str(device.vendorName() or "").strip().lower()
                name = str(device.name() or "").strip().lower()
                device_type = int(device.type())
                gpu_type = int(getattr(cv2.ocl.Device, "TYPE_GPU", 4))
                if not vendor and not name:
                    result = (False, "OpenCL device vendor/name are empty. On Mesa Rusticl, try RUSTICL_ENABLE=radeonsi.")
                elif device_type != gpu_type:
                    result = (False, "The default OpenCL device is not a GPU.")
                elif not any(token in vendor + " " + name for token in
                             ("amd", "advanced micro devices", "radeon", "radeonsi", "polaris")):
                    result = (False, f"OpenCL device is not identified as AMD/Radeon ({vendor or 'unknown'} / {name or 'unknown'}).")
                else:
                    get_targets = getattr(cv2.dnn, "getAvailableTargets", None)
                    backend = getattr(cv2.dnn, "DNN_BACKEND_OPENCV", None)
                    if not callable(get_targets) or backend is None:
                        targets = ()
                    else:
                        targets = get_targets(backend)
                    opencl_targets = tuple(
                        target for target in (
                            getattr(cv2.dnn, "DNN_TARGET_OPENCL", None),
                            getattr(cv2.dnn, "DNN_TARGET_OPENCL_FP16", None),
                        ) if target is not None
                    )
                    if not opencl_targets or not any(target in targets for target in opencl_targets):
                        result = (False, "OpenCV DNN has no OpenCL target for this build/device.")
                    else:
                        cv2.ocl.setUseOpenCL(True)
                        if not cv2.ocl.useOpenCL():
                            result = (False, "OpenCV could not enable OpenCL. On Mesa Rusticl, try RUSTICL_ENABLE=radeonsi.")
                        else:
                            result = (True, "")
    except Exception as exc:
        result = (False, f"Radeon OpenCL detection failed: {exc}. Check RUSTICL_ENABLE=radeonsi on Mesa Rusticl.")
    _RADEON_OPENCL_PROBE_CACHE = result
    return result


def radeon_opencl_available():
    """Detect an AMD GPU and an OpenCL DNN target usable by this OpenCV build."""
    try:
        if _RADEON_OPENCL_PROBE_CACHE is None:
            _probe_radeon_opencl()
        return bool(_RADEON_OPENCL_PROBE_CACHE[0])
    except Exception:
        # Optional accelerator probing must never prevent application startup.
        return False


def available_object_backends():
    """Return available accelerator IDs; do not fail startup for optional hardware."""
    found = []
    hailo_ok, _hailo_error = hailo_availability()
    if hailo_ok:
        found.append("hailo")
    if nvidia_cuda_available():
        found.append("nvidia")
    if radeon_opencl_available():
        found.append("radeon")
    return found


class NvidiaObjectDetector:
    """YOLOv8 ONNX object detector, explicitly accelerated by NVIDIA CUDA."""

    INPUT_SIZE = 640

    def __init__(self, model_path=DEFAULT_NVIDIA_OBJECT_MODEL, confidence=0.35,
                 use_cuda=True, use_opencl=False):
        self.use_cuda = bool(use_cuda)
        self.use_opencl = bool(use_opencl)
        self.backend = "nvidia" if self.use_cuda else "radeon" if self.use_opencl else "cpu"
        if self.use_cuda and not nvidia_cuda_available():
            raise RuntimeError("aucun périphérique CUDA NVIDIA accessible via OpenCV")
        if self.use_opencl and not radeon_opencl_available():
            raise RuntimeError(
                "aucun GPU AMD Radeon/OpenCL utilisable via OpenCV (vérifiez la "
                "plateforme ICD avec clinfo, le runtime OpenCL AMD et le support DNN OpenCL d'OpenCV)")
        self.model_path = os.path.expanduser(model_path)
        self.confidence = float(confidence)
        if not os.path.isfile(self.model_path) or os.path.getsize(self.model_path) < 100_000:
            if os.path.abspath(self.model_path) != os.path.abspath(DEFAULT_NVIDIA_OBJECT_MODEL):
                raise RuntimeError(f"Modèle ONNX absent ou invalide : {self.model_path}")
            accelerator = "CUDA" if self.use_cuda else "OpenCL" if self.use_opencl else "CPU"
            _log_print(f"Téléchargement du modèle YOLOv8n ONNX ({accelerator}) : {self.model_path}")
            download_file(NVIDIA_OBJECT_MODEL_URL, self.model_path)
        # AMD selection is made during radeon_opencl_available(), before
        # cv2.ocl.haveOpenCL()/device initialization; DNN follows that probe.
        self.net = cv2.dnn.readNetFromONNX(self.model_path)
        if self.use_cuda:
            self.net.setPreferableBackend(cv2.dnn.DNN_BACKEND_CUDA)
            self.net.setPreferableTarget(cv2.dnn.DNN_TARGET_CUDA)
        elif self.use_opencl:
            self.net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
            self.net.setPreferableTarget(cv2.dnn.DNN_TARGET_OPENCL)
        else:
            self.net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
            self.net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
        self.output_names = self.net.getUnconnectedOutLayersNames()
        if self.use_cuda or self.use_opencl:
            # A visible device and successful target configuration are not
            # proof that this model can execute. Run a real-shaped warm-up
            # inference before declaring the accelerator usable.
            probe = np.zeros((1, 3, self.INPUT_SIZE, self.INPUT_SIZE), dtype=np.float32)
            self.net.setInput(probe)
            self.net.forward(self.output_names)
            if self.use_cuda:
                _log_print("Vérification d’exécution NVIDIA CUDA réussie "
                      "(inférence YOLOv8 ONNX de démarrage).")

    def detect(self, frame):
        """Return COCO detections with boxes mapped into source-frame pixels."""
        height, width = frame.shape[:2]
        size = self.INPUT_SIZE
        scale = min(size / width, size / height)
        resized_w, resized_h = int(round(width * scale)), int(round(height * scale))
        resized = cv2.resize(frame, (resized_w, resized_h))
        left, top = (size - resized_w) // 2, (size - resized_h) // 2
        canvas = np.full((size, size, 3), 114, dtype=np.uint8)
        canvas[top:top + resized_h, left:left + resized_w] = resized
        blob = cv2.dnn.blobFromImage(canvas, 1.0 / 255.0, (size, size), swapRB=True)
        self.net.setInput(blob)
        raw = self.net.forward(self.output_names)
        output = np.asarray(raw[0] if isinstance(raw, (list, tuple)) else raw)
        output = np.squeeze(output)
        if output.ndim != 2:
            raise RuntimeError(f"Sortie YOLOv8 ONNX inattendue : {output.shape}")
        if output.shape[0] in (84, 85) and output.shape[1] > output.shape[0]:
            output = output.T
        if output.shape[1] < 5:
            raise RuntimeError(f"Sortie YOLOv8 ONNX inattendue : {output.shape}")
        class_count = min(len(COCO_LABELS), output.shape[1] - 4)
        boxes, scores, class_ids = [], [], []
        for row in output:
            class_scores = row[4:4 + class_count]
            class_id = int(np.argmax(class_scores))
            score = float(class_scores[class_id])
            if score < self.confidence:
                continue
            cx, cy, box_w, box_h = map(float, row[:4])
            x = (cx - box_w / 2 - left) / scale
            y = (cy - box_h / 2 - top) / scale
            box_w /= scale
            box_h /= scale
            x1, y1 = max(0, x), max(0, y)
            x2, y2 = min(width, x + box_w), min(height, y + box_h)
            if x2 > x1 and y2 > y1:
                boxes.append([int(round(x1)), int(round(y1)),
                              int(round(x2 - x1)), int(round(y2 - y1))])
                scores.append(score)
                class_ids.append(class_id)
        if not boxes:
            return []
        detections = []
        # NMS is class-specific: overlapping boxes of different COCO classes
        # must not suppress one another.
        for class_id in sorted(set(class_ids)):
            class_indices = [i for i, candidate in enumerate(class_ids)
                             if candidate == class_id]
            selected = cv2.dnn.NMSBoxes(
                [boxes[i] for i in class_indices],
                [scores[i] for i in class_indices], self.confidence, 0.45)
            if selected is None:
                continue
            for local_index in np.asarray(selected).reshape(-1):
                index = class_indices[int(local_index)]
                x, y, box_w, box_h = boxes[index]
                detections.append({
                    "class_id": class_id, "label": COCO_LABELS[class_id],
                    "score": scores[index], "box": (x, y, box_w, box_h),
                })
        return detections

    def close(self):
        self.net = None


_LAST_OBJECT_BACKEND_STATE = None
_CURRENT_EFFECTIVE_OBJECT_BACKEND = None
_OBJECT_BACKEND_LOG_LOCK = threading.Lock()


def _object_backend_label(backend):
    """Human-readable processor label, kept distinct from the backend ID."""
    labels = {
        "auto": "Automatique",
        "hailo": "Hailo",
        "nvidia": "NVIDIA CUDA",
        "radeon": "AMD Radeon (OpenCL)",
        "cpu": "Processeur",
    }
    return labels.get(backend, str(backend))

def _log_object_backend_state(requested, effective, errors=()):
    """Log processor state changes once; never called per frame."""
    global _LAST_OBJECT_BACKEND_STATE, _CURRENT_EFFECTIVE_OBJECT_BACKEND
    state = (requested, effective, tuple((name, str(error)) for name, error in errors))
    with _OBJECT_BACKEND_LOG_LOCK:
        _CURRENT_EFFECTIVE_OBJECT_BACKEND = effective
        if state == _LAST_OBJECT_BACKEND_STATE:
            return
        _LAST_OBJECT_BACKEND_STATE = state
    requested_label = _object_backend_label(requested)
    if requested == "auto":
        message = (f"Processeur IA demandé : {requested_label} ; effectif : "
                   f"\033[7m{_object_backend_label(effective)} (sélection automatique)\033[27m.")
        if errors:
            details = "; ".join(f"{_object_backend_label(name)} : {error}"
                                for name, error in errors)
            message += f" Replis essayés : {details}."
    elif requested == effective:
        message = (f"Processeur IA effectif : "
                   f"\033[7m{_object_backend_label(effective)}\033[27m.")
    elif effective is None:
        details = "; ".join(f"{name}: {error}" for name, error in errors)
        message = (f"Processeur IA demandé : {requested_label} ; effectif : "
                   f"\033[7mdésactivé (aucun backend disponible)\033[27m {details}.")
    else:
        message = (f"Processeur IA demandé : {requested_label} ; effectif : "
                   f"\033[7m{_object_backend_label(effective)} (repli automatique)\033[27m.")
        if errors:
            details = "; ".join(f"{_object_backend_label(name)} : {error}"
                                for name, error in errors)
            message += f" Échec(s) avant repli : {details}."
    _log_print(message, file=sys.stderr if effective is None else sys.stdout)

def create_object_detector(hef_path=DEFAULT_OBJECT_MODEL, confidence=0.35,
                           backend="auto", exclude_backends=()):
    """Create requested accelerator, falling back safely through available backends."""
    preference = str(backend or "auto").lower()
    order = ["hailo", "nvidia", "radeon", "cpu"]
    if preference in order and preference != "cpu":
        order = [preference] + [item for item in order if item != preference]
    elif preference == "cpu":
        order = ["cpu"]
    excluded = {str(item).lower() for item in exclude_backends}
    if preference == "auto" and "nvidia" in excluded:
        # OpenCL discovery can return the Intel iGPU on hybrid laptops; never
        # treat it as an AMD Radeon fallback on a non-AMD host.
        excluded.add("radeon")
    order = [item for item in order if item not in excluded]
    errors = []
    for candidate in order:
        try:
            if candidate == "hailo":
                detector = HailoObjectDetector(hef_path, confidence)
            elif candidate == "nvidia":
                detector = NvidiaObjectDetector(confidence=confidence)
            elif candidate == "radeon":
                detector = NvidiaObjectDetector(confidence=confidence, use_cuda=False,
                                                use_opencl=True)
            else:
                detector = NvidiaObjectDetector(confidence=confidence, use_cuda=False)
            _log_object_backend_state(preference, candidate, errors)
            return detector
        except Exception as exc:
            # The no-device probe already emitted this one clear Python message.
            if not (candidate == "hailo" and str(exc) ==
                    "Hailo indisponible : aucun périphérique"):
                errors.append((candidate, exc))
    _log_object_backend_state(preference, None, errors)
    return None

def is_nixos():
    """Détecte NixOS par os-release et ses marqueurs usuels."""
    return (distro_id() == "nixos" or os.path.exists("/etc/NIXOS")
            or os.path.exists("/run/current-system"))


def offer_apt_install(missing):
    """Propose d'installer avec apt les prérequis manquants connus."""
    if not is_debian_like() or shutil.which("apt") is None:
        return False

    packages = set()
    for error in missing:
        for label, package in APT_PACKAGES.items():
            pillow_import_error = (label == "module Python Pillow (PIL)"
                                   and error.startswith("module Python Pillow : "))
            if error == label or error == package or error.startswith(label + " : ") or pillow_import_error:
                packages.add(package)
                break
    installable = sorted(packages)
    if not installable:
        return False

    _log_print("Paquets apt à installer : " + ", ".join(installable))
    try:
        answer = input("Les installer maintenant avec sudo apt ? [o/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    if answer not in ("o", "oui", "y", "yes"):
        return False

    command = ["apt", "install", "-y", *installable]
    if os.geteuid() != 0:
        command.insert(0, "sudo")
    try:
        result = subprocess.run(command)
    except OSError as exc:
        _log_print(f"Échec de l'installation apt : {exc}", file=sys.stderr)
        return False
    if result.returncode != 0:
        _log_print(f"Échec de l'installation apt (code {result.returncode}).", file=sys.stderr)
        return False

    os.execv(sys.executable, [sys.executable, os.path.abspath(__file__), *sys.argv[1:]])


# Noms de paquets fournis uniquement à titre d'aide : l'exécutable est toujours
# recherché dans PATH, car NixOS n'a pas de préfixe /usr/bin garanti.
COMMAND_PACKAGES = {
    "v4l2-ctl": ("v4l-utils", "v4l-utils"),
    "ffmpeg": ("ffmpeg", "ffmpeg"),
    "systemctl": ("systemd", "systemd"),
    "nix-shell": ("nix", "nix"),
    "busctl": ("systemd", "systemd"),
    "dbus-send": ("dbus", "dbus"),
}


def require_command(name):
    """Résout une commande via PATH et explique comment la fournir par distro."""
    executable = shutil.which(name)
    if executable:
        return executable
    apt_package, nix_package = COMMAND_PACKAGES.get(name, (name, name))
    if is_nixos():
        guidance = f"NixOS : ajouter {nix_package} à environment.systemPackages ou utiliser nix-shell -p {nix_package}."
    elif is_debian_like():
        guidance = f"Distribution Debian-like : installer le paquet avec sudo apt install {apt_package}."
    else:
        guidance = f"Installez le paquet fournissant {name} (Debian : sudo apt install {apt_package})."
    raise RuntimeError(f"Commande requise introuvable dans PATH : {name}. {guidance}")


_GTK4_MODULES = None
_GTK4_ERROR = None


def configure_gtk_renderer():
    """Allow renderer selection; cairo is the documented GL-failure fallback."""
    renderer = os.environ.get("FOLLOW_ME_GSK_RENDERER")
    if renderer and not os.environ.get("GSK_RENDERER"):
        os.environ["GSK_RENDERER"] = renderer
    if not os.environ.get("GSK_RENDERER"):
        # On systems with broken GL drivers, launch with GSK_RENDERER=cairo.
        # This inherited environment marker deduplicates child/re-exec logs.
        if not os.environ.get("FOLLOW_ME_RENDERER_LOGGED"):
            os.environ["FOLLOW_ME_RENDERER_LOGGED"] = "1"
            _log_print("GTK renderer default selected; if GL initialization fails, set GSK_RENDERER=cairo (or FOLLOW_ME_GSK_RENDERER=cairo).")


def require_gtk4():
    """Load GTK and GDK strictly at API 4.0; never negotiate down to GTK 3."""
    configure_gtk_renderer()
    global _GTK4_MODULES, _GTK4_ERROR
    if _GTK4_MODULES is not None:
        return _GTK4_MODULES
    if _GTK4_ERROR is not None:
        raise RuntimeError(_GTK4_ERROR)
    global gi, Gtk, Gdk
    try:
        import gi as _gi
        _gi.require_version("Gtk", "4.0")
        _gi.require_version("Gdk", "4.0")
        from gi.repository import Gdk as _Gdk, Gtk as _Gtk
        gi, Gtk, Gdk = _gi, _Gtk, _Gdk
        _GTK4_MODULES = (Gtk, Gdk)
        return _GTK4_MODULES
    except (ImportError, ValueError, OSError) as exc:
        _GTK4_ERROR = (
            "GTK 4.0 est obligatoire : impossible de charger Gtk/Gdk 4.0 via "
            f"PyGObject ({exc}). Installez PyGObject et GTK 4 avec leurs données "
            "d'introspection (Debian : python3-gi gir1.2-gtk-4.0 ; NixOS : gtk4 "
            "et pygobject3). Aucun repli vers GTK 3 n'est autorisé."
        )
        raise RuntimeError(_GTK4_ERROR) from exc


def quick_missing(need_tray=False, need_gui=False, need_virtual_video=False,
                  need_hailo=False):
    """Prérequis Python/système minimaux, sans afficher de chemin local."""
    missing = []
    try:
        require_gtk4()
    except RuntimeError as exc:
        missing.append(str(exc))
    if cv2 is None:
        missing.append("module Python cv2 (OpenCV)")
    elif not hasattr(cv2, "FaceDetectorYN"):
        missing.append("cv2.FaceDetectorYN (OpenCV récent avec YuNet)")
    if np is None:
        missing.append("module Python numpy")
    if need_hailo:
        hailo_ok, hailo_error = hailo_availability()
        if not hailo_ok:
            missing.append(hailo_error or "Hailo indisponible")
    if need_tray:
        # Do not import pystray during the host-Python bootstrap probe: loading
        # its GUI backend can conflict with GTK 4. Check only installation;
        # the GTK 3 import occurs in the isolated child process.
        try:
            if importlib.util.find_spec("pystray") is None:
                missing.append("module Python pystray")
        except (ImportError, ValueError) as exc:
            missing.append(f"module Python pystray : {exc}")
        try:
            if importlib.util.find_spec("PIL") is None:
                missing.append("module Python Pillow (PIL)")
        except (ImportError, ValueError):
            missing.append("module Python Pillow (PIL)")
        try:
            if importlib.util.find_spec("gi") is None:
                missing.append("module Python PyGObject (gi)")
        except (ImportError, ValueError):
            missing.append("module Python PyGObject (gi)")
    if need_hailo and is_nixos() and not os.environ.get("FOLLOW_ME_NIX_SYSTEM"):
        missing.append("module Python HailoRT absent du Python utilisé ; lancez follow-me")
    # v4l2-ctl is optional: video capture and safe non-PTZ operation do not
    # depend on it. Detailed checks report that hardware reset/zoom are limited.
    if need_virtual_video and shutil.which("ffmpeg") is None:
        missing.append("ffmpeg")
    # Preview uses GTK 4 Gdk.MemoryTexture; OpenCV GUI backends are irrelevant.
    return missing


def ensure_nix_environment(need_tray=False, need_gui=False, need_virtual_video=False,
                           need_hailo=False):
    """Sur NixOS, relance dans le shell Nix intégré si un prérequis manque."""
    missing = quick_missing(need_tray, need_gui, need_virtual_video, need_hailo)
    # The integrated fallback environment does not include proprietary HailoRT;
    # do not relaunch repeatedly when the selected system Python lacks the wheel.
    if not missing or os.environ.get("FOLLOW_ME_IN_NIX_SHELL"):
        return
    if need_hailo:
        raise RuntimeError(
            "HailoRT doit être fourni par l’environnement follow-me NixOS. "
            "Reconstruisez le système et lancez follow-me plutôt que python3."
        )
    if not (is_nixos() and shutil.which("nix-shell")):  
        return
    _log_print("Prérequis manquants : " + ", ".join(missing) + ".", file=sys.stderr)
    fd, shell_file = tempfile.mkstemp(prefix="follow-me-", suffix=".nix")
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(SHELL_NIX)
    _log_print("NixOS détecté : lancement du shell de dépendances intégré…", file=sys.stderr)
    script = os.path.abspath(__file__)
    # Resolve python3 inside nix-shell so its withPackages environment supplies
    # opencv/numpy/Pillow/pystray/PyGObject/GTK 4. An absolute host-Python path here would
    # bypass the Nix interpreter even though nix-shell correctly populated PATH.
    cmd = "python3 " + " ".join(shlex.quote(arg) for arg in [script, *sys.argv[1:]])
    env = {**os.environ, "FOLLOW_ME_IN_NIX_SHELL": "1"}
    nix_shell = shutil.which("nix-shell")
    if not nix_shell:
        return
    os.execvpe(nix_shell, [nix_shell, shell_file, "--run", cmd], env)


def tray_environment_status():
    """Check the session bus and StatusNotifier host without assuming KDE."""
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return False, "aucune session DBus détectée"
    probe = shutil.which("busctl")
    if probe:
        try:
            result = subprocess.run([probe, "--user", "status", "org.kde.StatusNotifierWatcher"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=2)
            if result.returncode == 0:
                return True, "session DBus et StatusNotifier disponibles"
        except (OSError, subprocess.SubprocessError):
            pass
    dbus_send = shutil.which("dbus-send")
    if dbus_send:
        try:
            result = subprocess.run([dbus_send, "--session", "--dest=org.freedesktop.DBus",
                                     "/org/freedesktop/DBus", "org.freedesktop.DBus.ListNames"],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    text=True, timeout=2)
            if result.returncode == 0 and "org.kde.StatusNotifierWatcher" in result.stdout:
                return True, "session DBus et StatusNotifier disponibles"
        except (OSError, subprocess.SubprocessError):
            pass
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "inconnu")
    return False, (f"aucun hôte StatusNotifier détecté (bureau : {desktop}); "
                   "l’icône de tray peut être invisible. Vérifiez la prise en charge "
                   "de la zone de notification ; le script ne peut pas installer "
                   "ni activer une extension de bureau")


def is_gnome_session():
    """Detect GNOME from the standard desktop/session environment variables."""
    values = " ".join(os.environ.get(key, "") for key in
                      ("XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP",
                       "DESKTOP_SESSION", "GDMSESSION"))
    desktops = values.upper().replace(":", " ").replace("-", " ").split()
    return any(token == "GNOME" or token.startswith("GNOME") for token in desktops)


def should_disable_gnome_tray():
    """Avoid appindicator-specific startup when GNOME has no notifier host."""
    backend = os.environ.get("PYSTRAY_BACKEND", "xorg").lower()
    if not is_gnome_session() or backend != "appindicator":
        return False, ""
    available, detail = tray_environment_status()
    return not available, detail


# ----------------------------------------------------------------------
# Vérification détaillée des prérequis
# ----------------------------------------------------------------------

def check_prerequisites(args):
    """Vérifie les prérequis et affiche un rapport. Lève RuntimeError si bloquant."""
    errors = []
    warnings = []

    def ok(msg):
        _log_print(f"  \033[42;30m[OK]\033[0m    {msg}")

    def warn(msg):
        _log_print(f"  \033[43;30m[WARN]\033[0m   {msg}")
        warnings.append(msg)

    def fail(msg):
        _log_print(f"  \033[41;37m[ERREUR]\033[0m {msg}")
        errors.append(msg)

    _log_print("Vérification des prérequis :")

    ok(f"OpenCV {cv2.__version__}")
    if hasattr(cv2, "FaceDetectorYN"):
        ok("cv2.FaceDetectorYN disponible")
    else:
        fail("cv2.FaceDetectorYN absent : OpenCV >= 4.5.4 requis")

    model = os.path.expanduser(args.model)
    if os.path.isfile(model) and os.path.getsize(model) >= 100_000:
        ok(f"Modèle YuNet : {model}")
    else:
        # Nix-store paths and explicit unwritable paths must never be download
        # destinations. Fall back to a user cache only for the packaged default.
        if (os.path.abspath(model) == os.path.abspath(DEFAULT_MODEL)
                and not os.access(os.path.dirname(model), os.W_OK)):
            model = os.path.join(
                os.path.expanduser("~/.cache/follow_me/models"), MODEL_NAME
            )
        os.makedirs(os.path.dirname(os.path.abspath(model)), exist_ok=True)
        if download_model(model):
            args.model = model
            ok(f"Modèle YuNet : {model}")
        else:
            fail(
                f"Modèle YuNet absent ou invalide : {model} ; téléchargement automatique échoué.\n"
                f"         curl -L --fail -o '{model}' {MODEL_URL}"
            )

    try:
        build = cv2.getBuildInformation()
    except cv2.error:
        build = ""

    def build_flag(name):
        for line in build.splitlines():
            if line.strip().startswith(name + ":"):
                return "YES" in line
        return None

    v4l = build_flag("V4L/V4L2")
    if v4l is False:
        fail("OpenCV compilé sans support V4L2")
    elif v4l:
        ok("Support V4L2 dans OpenCV")

    if args.device:
        dev = os.path.expanduser(args.device)
        if not os.path.exists(dev):
            fail(f"Périphérique introuvable : {dev}")
        elif not os.access(dev, os.R_OK | os.W_OK):
            fail(f"Droits insuffisants sur {dev} (ajoute ton utilisateur au groupe 'video')")
        else:
            ok(f"Périphérique accessible : {dev}")
    else:
        paths = glob.glob("/dev/v4l/by-id/*-video-index*")
        if not paths:
            paths = glob.glob("/dev/video[0-9]*")
        if not paths:
            fail("Aucun périphérique vidéo /dev/v4l/by-id ou /dev/videoN (caméra branchée ?)")
        else:
            denied = [p for p in paths if not os.access(p, os.R_OK | os.W_OK)]
            if denied:
                fail("Droits insuffisants sur : " + ", ".join(denied) + " (groupe 'video' ?)")
            else:
                ok(f"{len(paths)} nœud(s) vidéo accessible(s)")

    if shutil.which("v4l2-ctl"):
        ok("v4l2-ctl disponible")
    else:
        warn("v4l2-ctl absent ; reset matériel et zoom matériel indisponibles, vidéo seul toujours possible.")

    if args.no_auto_zoom:
        ok("Zoom automatique désactivé par option")
    elif not shutil.which("v4l2-ctl"):
        warn("Zoom auto matériel indisponible : v4l2-ctl absent.")

    # VirtualVideo : signaler tôt l'absence probable de loopback/ffmpeg.
    if getattr(args, "virtual_video", False):
        if shutil.which("ffmpeg") is None:
            if is_nixos():
                ffmpeg_advice = "ajoute ffmpeg à environment.systemPackages ou utilise nix-shell -p ffmpeg"
            else:
                ffmpeg_advice = "installe ffmpeg avec sudo apt install ffmpeg"
            warn("VirtualVideo : ffmpeg absent ; " + ffmpeg_advice +
                 "; la caméra virtuelle ne pourra pas être alimentée.")
        if find_loopback_device(
                os.path.expanduser(args.virtual_device)
                if getattr(args, "virtual_device", None) else None) is None:
            warn("VirtualVideo : aucun périphérique v4l2loopback détecté ; "
                 "vérifie que le module et son nœud /dev/videoN sont présents, "
                 "ou indique-le avec --virtual-device. Voir le bloc d'explication "
                 "affiché au démarrage du suivi.")

    if args.preview:
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            fail("--preview demandé sans session graphique (DISPLAY/WAYLAND_DISPLAY absents)")
        try:
            require_gtk4()
            ok("Rendu aperçu GTK 4 disponible (indépendant du backend GUI d’OpenCV)")
        except RuntimeError as exc:
            fail(f"Rendu aperçu GTK 4 indisponible : {exc}")

    if warnings:
        _log_print(f"  {len(warnings)} avertissement(s).")
    if errors:
        raise RuntimeError(f"{len(errors)} prérequis manquant(s) ; corrige-les puis relance.")
    _log_print("Tous les prérequis bloquants sont satisfaits.\n")


# ----------------------------------------------------------------------
# Utilitaires et contrôle PTZ
# ----------------------------------------------------------------------

def clamp(value, minimum, maximum):
    return max(minimum, min(maximum, value))


def snap(value, control):
    """Arrondit sur la grille minimum + n * step."""
    minimum, maximum, step = control
    value = clamp(value, minimum, maximum)
    value = minimum + round((value - minimum) / step) * step
    return int(clamp(value, minimum, maximum))


class PTZCamera:
    def __init__(self, path):
        self.path = path
        self.fd = None
        self.last_motor_ts = 0.0
        self.motorized = False
        self.absolute = False
        self.mode = "non-motorisée"
        self.pan_range = self.tilt_range = None
        try:
            self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
            self._detect_caps()
        except Exception:
            self.close()
            raise

    def query(self, cid, require_read=False):
        q = V4L2QueryCtrl()
        q.id = cid
        try:
            fcntl.ioctl(self.fd, VIDIOC_QUERYCTRL, q)
        except OSError as exc:
            if exc.errno in (errno.EINVAL, errno.ENOTTY):
                return None
            raise
        forbidden = FLAG_DISABLED | FLAG_READ_ONLY | FLAG_INACTIVE
        if q.flags & forbidden:
            return None
        if require_read and q.flags & FLAG_WRITE_ONLY:
            return None
        return q.minimum, q.maximum, max(1, q.step)

    def get(self, cid):
        ctrl = V4L2Control(cid, 0)
        fcntl.ioctl(self.fd, VIDIOC_G_CTRL, ctrl)
        return ctrl.value

    def set(self, cid, value):
        ctrl = V4L2Control(cid, int(value))
        fcntl.ioctl(self.fd, VIDIOC_S_CTRL, ctrl)

    def _detect_caps(self):
        pan = self.query(PAN_ABS, require_read=True)
        tilt = self.query(TILT_ABS, require_read=True)
        if pan is not None and tilt is not None:
            try:
                pan_value = self.get(PAN_ABS)
                tilt_value = self.get(TILT_ABS)
            except OSError:
                pass
            else:
                self.motorized = True
                self.absolute = True
                self.mode = "absolu"
                self.pan_range = pan
                self.tilt_range = tilt
                self.pan_target = float(pan_value)
                self.tilt_target = float(tilt_value)
                self.pan_sent = pan_value
                self.tilt_sent = tilt_value
                return
        pan = self.query(PAN_REL)
        tilt = self.query(TILT_REL)
        if pan is None or tilt is None:
            # Ordinary webcams remain usable for video; importantly, never issue
            # pan/tilt commands when the driver exposes no complete motor axis.
            self.motorized = False
            _log_print(f"[INFO] {self.path} : contrôles pan/tilt absents ; mode vidéo seul.")
            return
        self.motorized = True
        self.absolute = False
        self.mode = "relatif"
        self.pan_range = pan
        self.tilt_range = tilt
        self.pan_pending = 0.0
        self.tilt_pending = 0.0

    def refresh_absolute(self):
        if not self.motorized:
            return
        if self.absolute:
            self.pan_sent = self.get(PAN_ABS)
            self.tilt_sent = self.get(TILT_ABS)
            self.pan_target = float(self.pan_sent)
            self.tilt_target = float(self.tilt_sent)

    def center(self):
        if not self.motorized:
            return False
        if self.absolute:
            pmin, pmax, _ = self.pan_range
            tmin, tmax, _ = self.tilt_range
            pan = snap((pmin + pmax) / 2, self.pan_range)
            tilt = snap((tmin + tmax) / 2, self.tilt_range)
            self.set(PAN_ABS, pan)
            self.set(TILT_ABS, tilt)
            self.pan_sent = pan
            self.tilt_sent = tilt
            self.pan_target = float(pan)
            self.tilt_target = float(tilt)
        else:
            if self.query(PAN_RESET) is None or self.query(TILT_RESET) is None:
                return False
            self.set(PAN_RESET, 1)
            self.set(TILT_RESET, 1)
            self.pan_pending = 0.0
            self.tilt_pending = 0.0
        self.last_motor_ts = time.monotonic()
        return True

    def move(self, pan_delta, tilt_delta, min_interval, max_delta,
             invert_pan=False, invert_tilt=True):
        if not self.motorized:
            return False
        pan_delta = -pan_delta if invert_pan else pan_delta
        tilt_delta = -tilt_delta if invert_tilt else tilt_delta
        now = time.monotonic()
        if now - self.last_motor_ts < min_interval:
            return False
        pan_delta = clamp(pan_delta, -max_delta, max_delta)
        tilt_delta = clamp(tilt_delta, -max_delta, max_delta)
        if self.absolute:
            pmin, pmax, _ = self.pan_range
            tmin, tmax, _ = self.tilt_range
            self.pan_target = clamp(self.pan_target + pan_delta, pmin, pmax)
            self.tilt_target = clamp(self.tilt_target + tilt_delta, tmin, tmax)
            pan = snap(self.pan_target, self.pan_range)
            tilt = snap(self.tilt_target, self.tilt_range)
            changed = False
            if pan != self.pan_sent:
                self.set(PAN_ABS, pan)
                self.pan_sent = pan
                changed = True
            if tilt != self.tilt_sent:
                self.set(TILT_ABS, tilt)
                self.tilt_sent = tilt
                changed = True
        else:
            self.pan_pending = clamp(self.pan_pending + pan_delta, -max_delta, max_delta)
            self.tilt_pending = clamp(self.tilt_pending + tilt_delta, -max_delta, max_delta)
            pan = snap(self.pan_pending, self.pan_range)
            tilt = snap(self.tilt_pending, self.tilt_range)
            changed = False
            if pan:
                self.set(PAN_REL, pan)
                self.pan_pending -= pan
                changed = True
            if tilt:
                self.set(TILT_REL, tilt)
                self.tilt_pending -= tilt
                changed = True
        if changed:
            self.last_motor_ts = now
        return changed

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def list_camera_devices():
    """Return detected capture nodes in stable order, preferring /dev/videoN."""
    paths = glob.glob("/dev/video[0-9]*")
    if paths:
        paths.sort(key=lambda path: int(re.search(r"/dev/video(\d+)$", path).group(1)))
    else:
        paths = sorted(glob.glob("/dev/v4l/by-id/*-video-index*"))
    result, seen = [], set()
    for path in paths:
        real = os.path.realpath(path)
        if real not in seen and os.path.exists(path):
            seen.add(real)
            result.append(path)
    return result


def select_camera(device):
    """Open the requested camera, or the first detected node by default."""
    path = os.path.expanduser(device) if device else None
    if not path:
        paths = list_camera_devices()
        if not paths:
            raise RuntimeError("Aucune caméra utilisable détectée (nœud /dev/videoN absent).")
        path = paths[0]
    if not os.path.exists(path):
        raise RuntimeError(f"Caméra sélectionnée introuvable : {path}")
    return PTZCamera(path)


def query_zoom_control(device):
    try:
        result = subprocess.run(
            [require_command("v4l2-ctl"), "-d", device, "--list-ctrls"],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        detail = getattr(exc, "stderr", None)
        return None, (detail.strip() if detail else str(exc))
    controls = {}
    for line in result.stdout.splitlines():
        match = re.match(
            r"^\s*(zoom_absolute|zoom_continuous|zoom_relative)"
            r"(?:\s+0x[0-9a-fA-F]+)?\s+\(([^)]*)\)\s*:", line
        )
        if not match:
            continue
        name, kind = match.groups()
        values = {key: int(value) for key, value in
                  re.findall(r"(min|max|step|default|value)=(-?\d+)", line)}
        flags_match = re.search(r"\bflags=([^ ]+)", line)
        flags = flags_match.group(1).strip("[]") if flags_match else ""
        controls[name] = (kind, values, flags, line.strip())
    for name in ("zoom_absolute", "zoom_continuous", "zoom_relative"):
        if name not in controls:
            continue
        kind, values, flags, line = controls[name]
        if "disabled" in flags or "inactive" in flags:
            continue
        if not all(key in values for key in ("min", "max", "step")):
            continue
        return {
            "name": name, "kind": kind,
            "minimum": values["min"], "maximum": values["max"],
            "step": max(1, abs(values["step"])),
            "default": values.get("default", values["min"]),
            "relative": name != "zoom_absolute",
        }, None
    if controls:
        details = "; ".join(f"{name}: {info[2] or 'bornes indisponibles'}"
                             for name, info in controls.items())
        return None, "contrôle zoom présent mais inutilisable (inactif/désactivé ou sans bornes): " + details
    return None, "aucun zoom_absolute, zoom_continuous ou zoom_relative dans --list-ctrls"


class ZoomController:
    """Zoom V4L2 borné, temporisé et piloté par le ratio de taille du visage."""

    def __init__(self, device, enabled=True, target_ratio=0.25,
                 max_step=None, max_zoom=3.0, min_interval=0.12, smoothing=0.55):
        self.device = device
        self.info, error = query_zoom_control(device)
        self.enabled = bool(enabled and self.info is not None)
        self.target_ratio = target_ratio
        self.min_interval = min_interval
        self.smoothing = smoothing
        self.filtered_ratio = None
        self.last_command_at = 0.0
        self.current = None
        self.digital = bool(enabled and self.info is None)
        self.max_zoom = float(max_zoom)
        self.control = self.info["name"] if self.info else None
        if self.info is None:
            self.current = 1.0
            self.digital = True
            self.enabled = bool(enabled)
            _log_print("Zoom auto : zoom numérique (aucun contrôle V4L2 zoom).")
        else:
            bounds = f"{self.info['minimum']}..{self.info['maximum']}"
            _log_print(f"Zoom auto : zoom matériel trouvé — contrôle {self.control}, plage {bounds}, pas {self.info['step']}.")
        if not enabled:
            _log_print("Zoom auto : désactivé par --no-auto-zoom.")
        if self.info is not None:
            self.minimum = self.info["minimum"]
            self.maximum = self.info["maximum"]
            self.control_step = self.info["step"]
            self.max_step = max_step if max_step is not None else 8 * self.control_step
            self.max_step = max(self.control_step,
                                int(round(self.max_step / self.control_step)) * self.control_step)
            if self.info["relative"]:
                if not (self.minimum < 0 < self.maximum):
                    _log_print(f"Zoom auto désactivé : {self.control} ne fournit pas de plage bidirectionnelle exploitable.", file=sys.stderr)
                    self.enabled = False
                    self.current = None
                elif enabled:
                    self.current = 0
            elif enabled:
                self._read_current()

    def _read_current(self):
        try:
            readback = subprocess.run(
                [require_command("v4l2-ctl"), "-d", self.device, f"--get-ctrl={self.control}"],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=5,
            )
            match = re.search(rf"{re.escape(self.control)}\s*:\s*(-?\d+)", readback.stdout)
            if not match:
                raise RuntimeError(f"valeur {self.control} absente de la réponse")
            self.current = int(match.group(1))
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            detail = getattr(exc, "stderr", None)
            _log_print(f"[AVERTISSEMENT] Lecture de {self.control} impossible : "
                  f"{detail.strip() if detail else exc}; zoom auto désactivé.", file=sys.stderr)
            self.enabled = False

    def _set_value(self, value, ratio=None):
        relative = self.info["relative"]
        if relative:
            value = max(self.minimum, min(self.maximum, int(value)))
            if value == 0:
                return False
        else:
            highest_valid = self.minimum + ((self.maximum - self.minimum) // self.control_step) * self.control_step
            value = clamp(snap(value, (self.minimum, self.maximum, self.control_step)),
                          self.minimum, highest_valid)
            if value == self.current:
                return False
        command = [require_command("v4l2-ctl"), "-d", self.device, f"--set-ctrl={self.control}={value}"]
        try:
            subprocess.run(command, check=True, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            detail = getattr(exc, "stderr", None) or getattr(exc, "stdout", None)
            _log_print(f"[AVERTISSEMENT] Commande {' '.join(command)} échouée : "
                  f"{detail.strip() if detail else exc}", file=sys.stderr)
            self.enabled = False
            return False
        if not relative:
            self.current = value
        self.last_command_at = time.monotonic()
        ratio_text = f" ratio={ratio:.3f}" if ratio is not None else ""
        _log_print(f"Zoom envoyé : contrôle={self.control}{ratio_text} "
              f"cible={self.target_ratio:.3f} valeur={value}" +
              (" (relatif)" if relative else ""))
        return True

    def reset(self):
        if self.info is None or self.current is None or self.info["relative"]:
            return False
        return self._set_value(self.info.get("default", self.minimum))

    def update(self, face_ratio):
        if not self.enabled or self.current is None:
            return False
        if self.filtered_ratio is None:
            self.filtered_ratio = face_ratio
        else:
            a = self.smoothing
            self.filtered_ratio = a * face_ratio + (1 - a) * self.filtered_ratio
        low = self.target_ratio * 0.9
        high = self.target_ratio * 1.1
        if low <= self.filtered_ratio <= high:
            return False
        now = time.monotonic()
        if now - self.last_command_at < self.min_interval:
            return False
        direction = 1 if self.filtered_ratio < low else -1
        ratio = self.filtered_ratio
        if self.digital:
            target = clamp(self.current * self.target_ratio / max(ratio, 1e-6), 1.0, self.max_zoom)
            delta = self.smoothing * (target - self.current)
            delta = clamp(delta, -0.08, 0.08)
            if abs(delta) < 0.001:
                return False
            self.current = clamp(self.current + delta, 1.0, self.max_zoom)
            self.last_command_at = now
            _log_print(f"Zoom numérique : ratio={ratio:.3f} facteur={self.current:.3f}")
            return True
        if self.info["relative"]:
            value = self.maximum if direction > 0 else self.minimum
        else:
            value = clamp(self.current + direction * self.max_step, self.minimum, self.maximum)
        return self._set_value(value, ratio=ratio)

    def update_lost(self, lost_seconds):
        if not self.enabled or not self.digital or self.current <= 1.0:
            return False
        now = time.monotonic()
        if lost_seconds <= 5.0 or now - self.last_command_at < self.min_interval:
            return False
        self.current = max(1.0, self.current - 0.02)
        self.last_command_at = now
        return True


def crop_center_zoom(frame, factor):
    factor = max(1.0, float(factor))
    if factor <= 1.0:
        return frame.copy()
    height, width = frame.shape[:2]
    crop_w = max(1, int(round(width / factor)))
    crop_h = max(1, int(round(height / factor)))
    x0 = (width - crop_w) // 2
    y0 = (height - crop_h) // 2
    cropped = frame[y0:y0 + crop_h, x0:x0 + crop_w]
    return cv2.resize(cropped, (width, height), interpolation=cv2.INTER_LINEAR)


def reset_camera(device, wait=3.0):
    command = [require_command("v4l2-ctl"), "-d", device, "--set-ctrl=pan_reset=1,tilt_reset=1"]
    try:
        subprocess.run(command, check=True, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", None)
        detail = detail.strip() if detail else str(exc)
        _log_print(f"[AVERTISSEMENT] Reset initial non exécuté par v4l2-ctl : {detail}", file=sys.stderr)
        return False
    _log_print(f"Reset pan/tilt envoyé ; stabilisation {wait:g} s…")
    time.sleep(max(0.0, wait))
    return True


# ----------------------------------------------------------------------
# Caméra virtuelle (v4l2loopback) — VirtualVideo
# ----------------------------------------------------------------------

def is_loopback_device(video_node):
    """Confirme par sysfs qu'un chemin /dev/videoN est bien un v4l2loopback."""
    base = "/sys/class/video4linux/" + os.path.basename(os.path.realpath(video_node))
    virtual_root = os.path.realpath("/sys/devices/virtual/video4linux")
    try:
        with open(os.path.join(base, "name"), encoding="utf-8") as stream:
            name = stream.read().strip().lower()
        sysfs_path = os.path.realpath(base)
        is_virtual = os.path.commonpath((virtual_root, sysfs_path)) == virtual_root
    except (OSError, ValueError):
        return False
    return is_virtual or "v4l2 loopback" in name


def find_loopback_device(preferred=None):
    """Trouve un nœud loopback, et refuse une cible explicite physique."""
    if preferred:
        return preferred if os.path.exists(preferred) and is_loopback_device(preferred) else None

    # Le champ sysfs "name" est le libellé de la carte (souvent personnalisé
    # avec card_label), pas le nom du pilote. Il n'inclut donc pas forcément
    # "v4l2 loopback". Les devices de v4l2loopback sont aussi publiés sous
    # /sys/devices/virtual/video4linux ; on reconnaît ce chemin indépendamment
    # du nom de carte. Le test du libellé conserve la compatibilité historique.
    for base in sorted(glob.glob("/sys/class/video4linux/video*")):
        video_node = "/dev/" + os.path.basename(base)
        if not os.path.exists(video_node):
            continue
        if is_loopback_device(video_node):
            return video_node
    return None


class VirtualFeeder:
    """Publish frames asynchronously; retain only the freshest queued frame."""

    def __init__(self, virtual, width, height, fps):
        # yuv420p requires even dimensions; both raw input and output use these.
        self.width = max(2, int(width) - int(width) % 2)
        self.height = max(2, int(height) - int(height) % 2)
        cmd = [
            require_command("ffmpeg"), "-hide_banner", "-loglevel", "warning",
            "-f", "rawvideo", "-pixel_format", "bgr24",
            "-video_size", f"{self.width}x{self.height}", "-framerate", str(fps),
            "-i", "pipe:0", "-an", "-c:v", "rawvideo",
            "-pix_fmt", "yuv420p", "-s", f"{self.width}x{self.height}",
            "-r", str(fps), "-f", "v4l2", virtual,
        ]
        self.virtual = virtual
        self.proc = None
        self.frames = queue.Queue(maxsize=1)
        self.stop_event = threading.Event()
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            raise RuntimeError(f"Lancement de ffmpeg impossible : {exc}") from exc
        time.sleep(0.15)
        if self.proc.poll() is not None:
            returncode = self.proc.returncode
            self.stop()
            raise RuntimeError(
                f"ffmpeg a quitté au démarrage (code {returncode}); "
                "vérifie les droits /dev/videoN et le format supporté par v4l2loopback."
            )
        self.thread = threading.Thread(target=self._writer, name="virtual-video-writer", daemon=True)
        self.thread.start()

    def _normalize_frame(self, frame):
        if np is None:
            raise RuntimeError("numpy requis pour le flux vidéo virtuel")
        height, width = frame.shape[:2]
        # Center-crop oversized frames and pad undersized frames consistently
        # with the dimensions declared to ffmpeg.
        y0, x0 = max(0, (height - self.height) // 2), max(0, (width - self.width) // 2)
        cropped = frame[y0:y0 + min(height, self.height), x0:x0 + min(width, self.width)]
        if cropped.shape[0] == self.height and cropped.shape[1] == self.width:
            return np.ascontiguousarray(cropped)
        output = np.zeros((self.height, self.width, 3), dtype=frame.dtype)
        oy, ox = max(0, (self.height - cropped.shape[0]) // 2), max(0, (self.width - cropped.shape[1]) // 2)
        output[oy:oy + cropped.shape[0], ox:ox + cropped.shape[1]] = cropped
        return output

    def feed(self, frame):
        if self.stop_event.is_set() or self.proc is None or self.proc.poll() is not None:
            return
        try:
            item = self._normalize_frame(frame).tobytes()
            try:
                self.frames.put_nowait(item)
            except queue.Full:
                try:
                    self.frames.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self.frames.put_nowait(item)
                except queue.Full:
                    pass
        except Exception as exc:
            _log_print(f"[AVERTISSEMENT] Préparation du flux virtuel impossible : {exc}", file=sys.stderr)

    def _writer(self):
        while not self.stop_event.is_set():
            try:
                frame = self.frames.get(timeout=0.1)
            except queue.Empty:
                continue
            proc = self.proc
            if proc is None or proc.stdin is None or proc.poll() is not None:
                break
            try:
                proc.stdin.write(frame)
            except (BrokenPipeError, OSError) as exc:
                _log_print(f"[AVERTISSEMENT] Flux virtuel interrompu : {exc}", file=sys.stderr)
                self.stop_event.set()
                break

    def stop(self):
        if self.proc is None:
            return
        self.stop_event.set()
        proc = self.proc
        self.proc = None
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        thread = getattr(self, "thread", None)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
            if thread.is_alive():
                _log_print("[AVERTISSEMENT] Arrêt incomplet : worker VirtualVideo encore actif après 2 s.", file=sys.stderr)
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            proc.wait()


# ----------------------------------------------------------------------
# Capture vidéo
# ----------------------------------------------------------------------

class FreshCamera(LifecycleMixin):
    """The capture thread owns VideoCapture; a live owner blocks reopen."""
    _owners_lock = threading.Lock()
    _owners = {}

    def __init__(self, path, width, height, fps):
        self.path = path
        self.width = width
        self.height = height
        self.fps = fps
        self._set_lifecycle(LifecycleState.STARTING)
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.frame = None
        self.seq = 0
        self.error = None
        self._owner_key = os.path.realpath(path)
        with self._owners_lock:
            previous = self._owners.get(self._owner_key)
            if previous is not None and previous.is_alive():
                self._set_lifecycle(LifecycleState.FAILED)
                raise RuntimeError(f"Réouverture refusée : le thread propriétaire de {path} est encore actif.")
            self.thread = threading.Thread(target=self._reader, daemon=True,
                                           name=f"camera-capture-{os.path.basename(path)}")
            self._owners[self._owner_key] = self.thread
            self.thread.start()

    def _reader(self):
        cap = None
        try:
            cap = cv2.VideoCapture(self.path, cv2.CAP_V4L2)
            if not cap.isOpened():
                raise RuntimeError(f"Impossible d'ouvrir {self.path} en capture.")
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
            cap.set(cv2.CAP_PROP_FPS, self.fps)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            self._set_lifecycle(LifecycleState.RUNNING)
            while not self.stop.is_set():
                ok, frame = cap.read()
                if not ok or frame is None:
                    self.stop.wait(0.02)
                    continue
                with self.lock:
                    self.frame = frame
                    self.seq += 1
        except Exception as exc:
            with self.lock:
                self.error = exc
            self._set_lifecycle(LifecycleState.FAILED)
        finally:
            if cap is not None:
                cap.release()
            if self.lifecycle_state != LifecycleState.FAILED:
                self._set_lifecycle(LifecycleState.STOPPED)

    def latest(self, last_seq):
        with self.lock:
            if self.error is not None:
                raise RuntimeError(f"Erreur de capture : {self.error}")
            if self.frame is None or self.seq == last_seq:
                return None, last_seq
            return self.frame.copy(), self.seq

    def close(self):
        self._set_lifecycle(LifecycleState.STOPPING)
        self.stop.set()
        self.thread.join(timeout=2.0)
        if self.thread.is_alive():
            _log_print("[AVERTISSEMENT] Arrêt incomplet : le pilote bloque encore une lecture caméra après 2 s ; réouverture refusée tant que le thread vit.", file=sys.stderr)
            return False
        self._set_lifecycle(LifecycleState.STOPPED)
        return True

# Suivi
# ----------------------------------------------------------------------

def axis_step(error, deadzone, gain):
    if abs(error) <= deadzone:
        return 0.0
    effective = error - math.copysign(deadzone, error)
    return gain * effective


def associate_face_with_object(face, detections, preferred_label=None,
                              min_face_coverage=0.5):
    """Match the tracked YuNet face to a detector box containing that face."""
    if face is None:
        return None
    fx, fy, fw, fh = map(float, face[:4])
    face_area = max(1.0, fw * fh)
    best = None
    best_rank = (0, min_face_coverage, -1.0)
    for detection in detections or ():
        ox, oy, ow, oh = map(float, detection["box"])
        ix = max(0.0, min(fx + fw, ox + ow) - max(fx, ox))
        iy = max(0.0, min(fy + fh, oy + oh) - max(fy, oy))
        coverage = (ix * iy) / face_area
        rank = (
            1 if preferred_label and detection["label"] == preferred_label else 0,
            coverage,
            float(detection["score"]),
        )
        if coverage >= min_face_coverage and rank > best_rank:
            best = detection
            best_rank = rank
    return best


def apply_manual_direction_inversion(pan, tilt, invert_left_right=False,
                                     invert_up_down=False):
    """Apply manual-pad axis inversions to button or keyboard directions."""
    return (-pan if invert_left_right else pan,
            -tilt if invert_up_down else tilt)


def apply_manual_video_transform(frame, flip_vertical=False, rotate_180=False):
    """Apply the manual preview/detection orientation options successively."""
    transformed = cv2.flip(frame, 0) if flip_vertical else frame
    if rotate_180:
        transformed = cv2.rotate(transformed, cv2.ROTATE_180)
    return transformed


def show_preview(frame, face, smooth, objects=None, target_status=None,
                 target_label=None, target_message=None):
    display = frame.copy()
    height, width = frame.shape[:2]
    sx = width / DETECT_W
    sy = height / DETECT_H

    if face is not None:
        x, y, w, h = face[:4]
        cv2.rectangle(
            display,
            (int(x * sx), int(y * sy)),
            (int((x + w) * sx), int((y + h) * sy)),
            (0, 255, 0),
            2,
        )

    for detection in objects or ():
        x, y, w, h = detection["box"]
        p1 = (int(x * sx), int(y * sy))
        p2 = (int((x + w) * sx), int((y + h) * sy))
        cv2.rectangle(display, p1, p2, (255, 180, 0), 2)
        caption = f"{detection['label']} {detection['score']:.2f}"
        draw_unicode_text(
            display, caption, (p1[0], max(0, p1[1] - 25)), 16, (0, 180, 255)
        )

    if smooth is not None:
        x = int(width / 2 + smooth[0] * sx)
        y = int(height / 2 + smooth[1] * sy)
        cv2.drawMarker(display, (x, y), (0, 0, 255),
                       cv2.MARKER_CROSS, 20, 2)

    if target_status:
        caption = tr(
            "target_confidence", label=target_status["label"],
            score=target_status["score"] * 100,
        )
    elif target_message:
        caption = target_message
    elif target_label:
        caption = tr("target_waiting", label=target_label)
    else:
        caption = ""
    draw_caption_banner(display, caption, height=40, size=19)
    effective_backend = _CURRENT_EFFECTIVE_OBJECT_BACKEND
    if effective_backend is not None:
        backend_text = f"effectif : {_object_backend_label(effective_backend)}"
        # Reverse-video style badge: warm light background and dark text,
        # deliberately unlike the regular white-on-charcoal caption above.
        badge_height = min(30, height)
        draw_caption_banner(
            display, backend_text, height=badge_height, size=16,
            color_rgb=(25, 25, 25), background_bgr=(0, 220, 255),
            padding=8, y_offset=min(40, max(0, height - badge_height)),
        )

    try:
        PREVIEW_QUEUE.put_nowait(display.copy())
    except queue.Full:
        try:
            PREVIEW_QUEUE.get_nowait()
        except queue.Empty:
            pass
        try:
            PREVIEW_QUEUE.put_nowait(display.copy())
        except queue.Full:
            pass
    return True


def parse_args():
    p = argparse.ArgumentParser(description="Suivi de visage PTZ V4L2")
    p.add_argument("-d", "--device", help="nœud V4L2 à utiliser")
    p.add_argument("--model", default=DEFAULT_MODEL, help="chemin du modèle ONNX")
    p.add_argument("--objects", action="store_true",
                   help="activer la détection d'objets (Hailo, NVIDIA CUDA, AMD Radeon/OpenCL ou CPU)")
    p.add_argument("--object-backend", choices=("auto", "hailo", "nvidia", "radeon", "cpu"),
                   default="auto", help="backend IA préféré (repli automatique si indisponible)")
    p.add_argument("--object-hef", default=DEFAULT_OBJECT_MODEL,
                   help="chemin du HEF YOLOv8n (téléchargé si absent)")
    p.add_argument("--object-conf", type=float, default=0.35,
                   help="seuil de confiance des objets (0 à 1)")
    p.add_argument("--track-object", metavar="CLASS",
                   help="suivre cette classe COCO (ex. person) au lieu du visage")
    p.add_argument("--width", type=int, default=640)
    p.add_argument("--height", type=int, default=480)
    p.add_argument("--fps", type=int, default=30)
    p.add_argument("--detect-every", type=int, default=2)
    p.add_argument("--score", type=float, default=0.5)
    p.add_argument("--smooth", type=float, default=0.6)
    p.add_argument("--deadzone", type=float, nargs=2, default=(16, 12),
                   metavar=("X", "Y"))
    p.add_argument("--kp-pan", type=float, default=6.0)
    p.add_argument("--kp-tilt", type=float, default=4.5)
    p.add_argument("--invert-pan", action="store_true", default=False,
                   help="inverser le sens du pan (désactivé par défaut)")
    p.add_argument("--invert-tilt", action=argparse.BooleanOptionalAction,
                   default=True,
                   help="inverser le tilt par défaut ; --no-invert-tilt pour désactiver")
    p.add_argument("--no-start-reset", action="store_true",
                   help="ne pas envoyer pan_reset/tilt_reset au lancement")
    p.add_argument("--motor-interval", type=float, default=0.06)
    p.add_argument("--max-delta", type=float, default=1000.0,
                   help="correction maximale par axe et commande")
    p.add_argument("--lost-recenter", type=float, default=3.0,
                   help="secondes avant recentrage ; 0 désactive")
    p.add_argument("--frame-timeout", type=float, default=5.0)
    p.add_argument("--no-auto-zoom", action="store_true",
                   help="désactiver le zoom automatique (actif par défaut)")
    p.add_argument("--zoom-target-ratio", type=float, default=0.25,
                   help="largeur de visage cible / largeur image (défaut : 0.25)")
    p.add_argument("--zoom-max", type=float, default=3.0,
                   help="facteur maximal du zoom numérique (défaut : 3.0)")
    p.add_argument("--zoom-step", type=float, default=None,
                   help="pas maximal par commande ; défaut : 3 pas du contrôle caméra")
    p.add_argument("--preview", action="store_true",
                   help="afficher l’aperçu pendant le suivi")
    p.add_argument("--preview-only", action="store_true",
                   help="ouvrir uniquement le flux webcam (sans modèle IA ni PTZ)")
    p.add_argument("--virtual-video", action="store_true",
                   help="partager le flux vers un périphérique v4l2loopback")
    p.add_argument("--virtual-device",
                   help="nœud loopback à utiliser (détection automatique sinon)")
    p.add_argument("--no-tray", action="store_true",
                   help="mode terminal sans icône ni panneau de réglages")
    p.add_argument("--no-reset", action="store_true",
                   help="ne pas recentrer après la première image ; le reset de démarrage reste actif")
    p.add_argument("--install-service", action="store_true",
                   help="installer le script comme service utilisateur systemd "
                        "(démarrage automatique avec la session NixOS) puis le démarrer")
    p.add_argument("--uninstall-service", action="store_true",
                   help="arrêter et supprimer le service systemd utilisateur")
    args = p.parse_args()
    if args.preview_only:
        args.preview = True
        args.no_tray = True

    floats = [
        args.score, args.smooth, *args.deadzone,
        args.kp_pan, args.kp_tilt, args.motor_interval,
        args.max_delta, args.lost_recenter, args.frame_timeout,
        args.zoom_target_ratio, args.zoom_max, args.object_conf,
    ]
    if args.zoom_step is not None:
        floats.append(args.zoom_step)
    if not all(math.isfinite(value) for value in floats):
        p.error("les paramètres numériques doivent être finis")
    if not (1 <= args.width <= MAX_W and 1 <= args.height <= MAX_H):
        p.error("la résolution demandée doit être comprise entre 1x1 et 640x480")
    if args.fps < 1 or args.detect_every < 1:
        p.error("--fps et --detect-every doivent être >= 1")
    if not (0 < args.score <= 1 and 0 < args.smooth <= 1):
        p.error("--score et --smooth doivent être compris entre 0 exclu et 1")
    if min(args.deadzone) < 0 or args.kp_pan < 0 or args.kp_tilt < 0:
        p.error("zones mortes et gains doivent être positifs ou nuls")
    if args.motor_interval < 0 or args.lost_recenter < 0:
        p.error("les intervalles doivent être positifs ou nuls")
    if args.max_delta <= 0 or args.frame_timeout <= 0:
        p.error("--max-delta et --frame-timeout doivent être > 0")
    if not 0 < args.zoom_target_ratio < 1:
        p.error("--zoom-target-ratio doit être compris entre 0 et 1")
    if args.zoom_max < 1:
        p.error("--zoom-max doit être >= 1")
    if args.zoom_step is not None and args.zoom_step <= 0:
        p.error("--zoom-step doit être > 0")
    if not 0 < args.object_conf <= 1:
        p.error("--object-conf doit être compris entre 0 exclu et 1")
    if args.track_object:
        normalized_class = args.track_object.strip().lower()
        if normalized_class not in COCO_LABELS:
            p.error("--track-object doit être l'une des 80 classes COCO")
        args.track_object = normalized_class
        args.objects = True
        args.ai_mode = "auto"
    elif args.objects:
        args.ai_mode = "auto"
    else:
        args.ai_mode = "off"
    args.object_backend = getattr(args, "object_backend", "auto")

    # Central validator is also applied in console/preview-only mode, where
    # load_settings() is intentionally skipped.
    cli_values = {
        "width": args.width, "height": args.height, "fps": args.fps,
        "kp_pan": args.kp_pan, "kp_tilt": args.kp_tilt,
        "deadzone": tuple(args.deadzone), "score": args.score,
        "smooth": args.smooth, "motor_interval": args.motor_interval,
        "max_delta": args.max_delta, "frame_timeout": args.frame_timeout,
        "lost_recenter": args.lost_recenter,
        "zoom_target_ratio": args.zoom_target_ratio, "zoom_max": args.zoom_max,
        "object_conf": args.object_conf, "detect_every": args.detect_every,
        "zoom_step": args.zoom_step if args.zoom_step is not None else 1.0,
    }
    safe_values = {
        "width": 640, "height": 480, "fps": 30, "kp_pan": 6.0,
        "kp_tilt": 4.5, "deadzone": (16.0, 12.0), "score": 0.5,
        "smooth": 0.6, "motor_interval": 0.06, "max_delta": 1000.0,
        "frame_timeout": 5.0, "lost_recenter": 3.0,
        "zoom_target_ratio": 0.25, "zoom_max": 3.0,
        "object_conf": 0.35, "detect_every": 2, "zoom_step": 1.0,
    }
    clean = validate_settings(cli_values, defaults=safe_values,
                              include_cli=True, warn=False)
    for key, value in clean.items():
        if key == "deadzone":
            args.deadzone = value
        elif key == "zoom_step" and args.zoom_step is not None:
            args.zoom_step = value
        elif hasattr(args, key):
            setattr(args, key, value)
    return args


def _consume_camera_reset(reset_queue, ptz, zoom):
    """Consume queued reset requests on the tracking thread without reopening capture."""
    if reset_queue is None:
        return False
    try:
        reset_queue.get_nowait()
    except queue.Empty:
        return False
    reset_camera(ptz.path, wait=0.0)
    if zoom is not None:
        if zoom.digital:
            zoom.current = 1.0
            zoom.filtered_ratio = None
            zoom.last_command_at = time.monotonic()
        elif zoom.info is not None:
            zoom.reset()
    return True


def run_tracking(args, live_settings=None, stop=None, reset_queue=None):
    """Exécute sans modification la boucle PTZ historique, dans son thread."""
    global cv2
    if cv2 is None:
        try:
            import cv2 as _cv2
        except ImportError as exc:
            raise RuntimeError("OpenCV est absent ; vérifiez les dépendances.") from exc
        cv2 = _cv2
    if live_settings is not None:
        with live_settings["lock"]:
            initial = dict(live_settings["values"])
        ai_mode = initial.get("ai_mode", getattr(args, "ai_mode", "off"))
        args.object_backend = initial.get("ai_backend", getattr(args, "object_backend", "auto"))
        if ai_mode not in ("off", "auto"):
            ai_mode = "off"
        args.ai_mode = ai_mode
        args.objects = ai_mode != "off"
        args.zoom_max = initial["zoom_max"]
        args.zoom_target_ratio = initial["face_target"]
        args.deadzone = (initial["deadzone_x"], initial["deadzone_y"])
        args.kp_pan = 6.0 * initial["speed"]
        args.kp_tilt = 4.5 * initial["speed"]
        args.invert_tilt = initial["invert_y"]
        args.invert_pan = initial.get("invert_pan", args.invert_pan)
        args.preview = initial["preview"]
        args.no_auto_zoom = not initial["zoom_enabled"]
        args.virtual_video = bool(initial.get("virtual_video", False))
    check_prerequisites(args)
    model = os.path.expanduser(args.model)

    if not os.path.isfile(model):
        raise RuntimeError(f"Modèle YuNet introuvable : {model}")

    detector = cv2.FaceDetectorYN.create(
        model, "", (DETECT_W, DETECT_H), args.score, 0.6, 20
    )

    stop = stop if stop is not None else threading.Event()

    ptz = None
    cam = None
    feeder = None
    object_detector = None
    async_object_detector = None

    try:
        if args.objects:
            object_detector = create_object_detector(
                args.object_hef, args.object_conf, getattr(args, "object_backend", "auto"))
            if object_detector is not None:
                async_object_detector = AsyncObjectDetector(
                    object_detector,
                    auto_upgrade_hailo=(getattr(args, "object_backend", "auto") == "auto"),
                )
            else:
                args.objects = False
                args.ai_mode = "off"
                args.track_object = None
        else:
            _log_print("AI objets effective : désactivée (YuNet visage seul).")
        requested_device = os.path.expanduser(args.device) if args.device else ""
        ptz = select_camera(requested_device or None)
        if live_settings is not None:
            # A worker being stopped for a camera switch can finish startup
            # after the user has selected the replacement. Never let that stale
            # worker republish its old device/capabilities over the new choice.
            with live_settings["lock"]:
                values = live_settings["values"]
                selected_device = values.get("selected_device", "")
                matches_opened = (not selected_device or
                                  os.path.realpath(selected_device) == os.path.realpath(ptz.path))
                matches_requested = (not requested_device or
                                     os.path.realpath(requested_device) == os.path.realpath(ptz.path))
                if matches_opened and matches_requested:
                    values["selected_device"] = ptz.path
                    values["camera_motorized"] = bool(ptz.motorized)
        if not ptz.motorized:
            # La motorisation contrôle le déplacement, pas la détection. Garder
            # le détecteur actif pour dessiner/annoncer les objets sur le flux.
            if async_object_detector is not None:
                _log_print(
                    "Caméra sans moteurs PTZ : suivi motorisé désactivé, "
                    "détection d'objets conservée.")
            args.track_object = None
        _log_print(f"Motorisation PTZ : {'disponible' if ptz.motorized else 'indisponible'} ({ptz.mode}).")
        _log_print(
            f"Caméra : {ptz.path} ; mode {ptz.mode} ; "
            f"pan {ptz.pan_range} ; tilt {ptz.tilt_range}"
        )
        if not ptz.motorized and (args.track_object or getattr(args, "ai_mode", "off") == "auto"):
            _log_print("[AVERTISSEMENT] Caméra non motorisée : détection/aperçu possibles, suivi motorisé désactivé.")
        if not ptz.motorized:
            _log_print("Caméra non motorisée : resets et pan/tilt désactivés ; zoom disponible selon les contrôles caméra.")
        zoom = ZoomController(
            ptz.path, enabled=not args.no_auto_zoom,
            target_ratio=args.zoom_target_ratio, max_step=args.zoom_step,
            max_zoom=args.zoom_max,
        )
        if zoom.info is not None and zoom.enabled:
            _log_print(f"Cible zoom : ratio visage/image {args.zoom_target_ratio:.3f}; "
                  f"délai minimal {zoom.min_interval:.2f}s.")

        # Reset moteur distinct du recentrage logiciel --no-reset.
        if not args.no_start_reset and ptz.motorized:
            reset_camera(ptz.path)
        elif not ptz.motorized:
            _log_print("Reset matériel ignoré : caméra sans motorisation PTZ.")
        else:
            _log_print("Reset matériel de démarrage désactivé (--no-start-reset).")
        if ptz.motorized and zoom.info is not None:
            if zoom.reset():
                _log_print(f"Reset zoom démarrage : {zoom.current}.")
            else:
                _log_print("Zoom déjà à sa valeur de reset.")

        cam = FreshCamera(ptz.path, args.width, args.height, args.fps)
        virtual = None
        feeder_failed = False
        if getattr(args, "virtual_video", False):
            requested_virtual = (os.path.expanduser(args.virtual_device)
                                 if args.virtual_device else None)
            virtual = find_loopback_device(requested_virtual)
            if virtual is None:
                if requested_virtual and os.path.exists(requested_virtual):
                    _log_print(f"[AVERTISSEMENT] {requested_virtual} n'est pas identifié comme v4l2loopback ; "
                          "refus de l'ouvrir en sortie (la caméra source est ainsi protégée).",
                          file=sys.stderr)
                print_virtual_video_warning()
                virtual = None
            elif os.path.realpath(virtual) == os.path.realpath(ptz.path):
                _log_print("[AVERTISSEMENT] La sortie virtuelle désigne la caméra source ; partage désactivé.",
                      file=sys.stderr)
                virtual = None
                feeder_failed = True
            elif shutil.which("ffmpeg") is None:
                _log_print("[AVERTISSEMENT] VirtualVideo demandée mais ffmpeg est introuvable ; partage désactivé.",
                      file=sys.stderr)
                virtual = None
                feeder_failed = True

        last_seq = -1
        last_frame_at = time.monotonic()
        first_frame = True
        frame_index = 0
        warmup_frames_remaining = 12
        startup_search = True
        startup_search_started = time.monotonic()
        search_step_index = 0
        next_search_at = startup_search_started
        last_face = None
        object_detections = []
        associated_target = None
        new_object_result = False
        latched_target_status = None
        banner_status = None
        banner_last_activity = None
        banner_last_box = None
        banner_last_label = None
        last_object_result_generation = 0
        tracking_target = None
        lost_since = None
        recentered_for_loss = False
        smooth_x = 0.0
        smooth_y = 0.0
        has_smooth = False
        last_search_log_at = 0.0

        _log_print("Suivi actif : Ctrl+C ou q pour quitter.")

        while not stop.is_set():
            if _consume_camera_reset(reset_queue, ptz, zoom):
                # Reset only PTZ/zoom state. Keep FreshCamera, VirtualVideo, and
                # preview alive; force a clean detector reacquisition.
                startup_search = True
                startup_search_started = time.monotonic()
                search_step_index = 0
                next_search_at = startup_search_started
                last_face = None
                tracking_target = None
                associated_target = None
                latched_target_status = None
                lost_since = None
                recentered_for_loss = False
                has_smooth = False
                smooth_x = smooth_y = 0.0
            if live_settings is not None:
                with live_settings["lock"]:
                    current = dict(live_settings["values"])
                args.zoom_max = current["zoom_max"]
                args.zoom_target_ratio = current["face_target"]
                args.deadzone = (current["deadzone_x"], current["deadzone_y"])
                args.kp_pan = 6.0 * current["speed"]
                args.kp_tilt = 4.5 * current["speed"]
                args.invert_tilt = current["invert_y"]
                args.invert_pan = current.get("invert_pan", args.invert_pan)
                args.preview = current["preview"]
                if "zoom" in locals():
                    zoom.max_zoom = current["zoom_max"]
                    zoom.target_ratio = current["face_target"]
                    was_enabled = zoom.enabled
                    # Digital framing and a camera's zoom control do not
                    # require pan/tilt motorization. The PTZ gate here used to
                    # disable auto-zoom whenever the newly selected camera was
                    # non-PTZ, even though ZoomController supports digital zoom.
                    zoom.enabled = bool(current["zoom_enabled"] and
                                        (zoom.info is not None or zoom.digital))
                    if zoom.enabled and not was_enabled and zoom.current is None:
                        if zoom.info is not None and zoom.info["relative"]:
                            zoom.current = 0
                        elif zoom.info is not None:
                            zoom._read_current()
                    if zoom.digital and zoom.current is not None:
                        zoom.current = clamp(zoom.current, 1.0, zoom.max_zoom)
            # Capture the just-refreshed inversion value for this iteration;
            # both PTZ movement paths use this, never the startup setting.
            current_invert_tilt = args.invert_tilt
            frame, seq = cam.latest(last_seq)

            if frame is None:
                if time.monotonic() - last_frame_at > args.frame_timeout:
                    raise RuntimeError(
                        tr("no_new_frame")
                    )
                stop.wait(0.003)
                continue

            last_seq = seq
            last_frame_at = time.monotonic()
            frame_index += 1
            height, width = frame.shape[:2]
            if virtual is not None and feeder is None and not feeder_failed:
                try:
                    feeder = VirtualFeeder(virtual, width, height, args.fps)
                    _log_print(f"VirtualVideo active : copie {width}x{height} vers {virtual}. "
                          "Dans WhatsApp, sélectionner ce périphérique virtuel.")
                except (OSError, RuntimeError) as exc:
                    feeder_failed = True
                    _log_print(f"[AVERTISSEMENT] Démarrage VirtualVideo impossible : {exc}",
                          file=sys.stderr)
            if feeder is not None:
                feeder.feed(frame)

            if width > MAX_W or height > MAX_H:
                raise RuntimeError(
                    f"Résolution réelle {width}x{height} supérieure à "
                    "640x480 : arrêt avant commande PTZ."
                )

            if first_frame:
                first_frame = False
                _log_print(f"Capture réelle : {width}x{height}")

                if not args.no_reset and ptz.motorized:
                    if ptz.center():
                        _log_print("Recentrage initial…")
                        if stop.wait(1.5):
                            break
                        ptz.refresh_absolute()
                    else:
                        _log_print("Recentrage initial indisponible sur ce pilote.")

            # Les images capturées juste après l'ouverture ont souvent une
            # exposition/ balance des blancs transitoire. Les ignorer évite
            # une commande basée sur une détection initiale instable.
            if warmup_frames_remaining > 0:
                warmup_frames_remaining -= 1
                preview_frame = (crop_center_zoom(frame, zoom.current)
                                 if zoom.digital and zoom.enabled else frame)
                if args.preview and not show_preview(
                    preview_frame, None, None, target_status=banner_status,
                ):
                    break
                if warmup_frames_remaining == 0:
                    _log_print("Warm-up terminé (12 images ignorées).")
                continue

            # Digital zoom is applied to the captured frame before both face
            # detection and preview; remember this factor for PTZ calibration.
            detection_zoom = zoom.current if zoom.digital and zoom.enabled else 1.0
            zoomed_frame = (crop_center_zoom(frame, detection_zoom)
                            if zoom.digital and zoom.enabled else frame)
            detected_now = (
                frame_index % args.detect_every == 0 or last_face is None
            )

            if detected_now:
                new_object_result = False
                small = cv2.resize(zoomed_frame, (DETECT_W, DETECT_H))
                _, faces = detector.detect(small)

                if faces is None or len(faces) == 0:
                    last_face = None
                else:
                    # En présence de plusieurs visages, suivre le plus grand.
                    last_face = max(faces, key=lambda face: face[2] * face[3])
                if async_object_detector is not None:
                    async_object_detector.submit(small)
                    # Surface worker failures even when no new inference result
                    # was published; otherwise the previous detection could be
                    # treated as current indefinitely after the worker exits.
                    object_detections = async_object_detector.latest()
                    result_generation = async_object_detector.result_version()
                    if result_generation != last_object_result_generation:
                        new_object_result = True
                        last_object_result_generation = result_generation
                        if object_detections:
                            latest_object = max(object_detections, key=lambda item: item["score"])
                            latest_box = latest_object["box"]
                            is_new_object = banner_last_label != latest_object["label"]
                            moved = False
                            if banner_last_box is not None and not is_new_object:
                                old_x, old_y, old_w, old_h = banner_last_box
                                new_x, new_y, new_w, new_h = latest_box
                                old_c = (old_x + old_w / 2, old_y + old_h / 2)
                                new_c = (new_x + new_w / 2, new_y + new_h / 2)
                                moved = math.hypot(new_c[0] - old_c[0], new_c[1] - old_c[1]) > 12
                            if is_new_object or moved:
                                banner_status = dict(latest_object)
                                banner_last_activity = time.monotonic()
                                banner_last_box = latest_box
                                banner_last_label = latest_object["label"]
                            elif banner_status is not None and latest_object["score"] > banner_status["score"]:
                                banner_status = dict(latest_object)
                        if args.track_object and not any(
                                item["label"] == args.track_object
                                for item in object_detections):
                            latched_target_status = None
                else:
                    object_detections = []
                # With YOLO detections enabled but no --track-object, keep the
                # historical YuNet face PTZ target and only classify that face.
                associated_target = (
                    associate_face_with_object(
                        last_face, object_detections,
                        preferred_label=args.track_object,
                    )
                    if object_detector is not None and last_face is not None
                    else None
                )
                if associated_target is not None:
                    latched_target_status = dict(associated_target)
                elif last_face is None:
                    latched_target_status = None
                elif async_object_detector is not None and new_object_result:
                    # Clear a previous confidence only when a completed fresh
                    # Hailo result no longer supports the association.
                    latched_target_status = None
                if args.track_object or getattr(args, "ai_mode", "off") == "auto":
                    matching = [d for d in object_detections
                                if not args.track_object or d["label"] == args.track_object]
                    if matching:
                        chosen = max(matching, key=lambda d: d["score"])
                        x, y, w, h = chosen["box"]
                        tracking_target = (x, y, w, h)
                        associated_target = chosen
                        latched_target_status = dict(chosen)
                    else:
                        tracking_target = None
                        associated_target = None
                else:
                    tracking_target = last_face
                if not ptz.motorized:
                    tracking_target = None
                if tracking_target is None:
                    has_smooth = False

            if banner_status is not None and banner_last_activity is not None:
                if time.monotonic() - banner_last_activity >= 5.0:
                    banner_status = None
                    banner_last_activity = None

            if tracking_target is None:
                if (last_face is None
                        or (args.track_object and new_object_result
                            and associated_target is None)
                        or (async_object_detector is not None and new_object_result
                            and associated_target is None)):
                    latched_target_status = None
                if lost_since is None:
                    lost_since = time.monotonic()

                # Au démarrage, plutôt que de rester immobile ou de recentrer
                # en boucle, parcourir progressivement l'axe relatif. Les
                # commandes sont espacées et plafonnées par --max-delta.
                now = time.monotonic()
                if startup_search and ptz.motorized and now >= next_search_at:
                    sweep = (0, 1, 0, -1, 0, 1, 0, -1)
                    direction = sweep[search_step_index % len(sweep)]
                    search_step_index += 1
                    next_search_at = now + 1.0
                    if direction:
                        search_pan = direction * min(args.max_delta, 120.0)
                        ptz.move(
                            search_pan, 0.0, 0.0, args.max_delta,
                            args.invert_pan, current_invert_tilt,
                        )
                        if now - last_search_log_at >= 30.0:
                            _log_print("Recherche initiale : balayage horizontal progressif.")
                            last_search_log_at = now
                    if search_step_index >= len(sweep):
                        # Reboucler lentement tant que le visage demeure perdu.
                        search_step_index = 0

                if (
                    ptz.motorized
                    and not startup_search
                    and args.lost_recenter > 0
                    and not recentered_for_loss
                    and time.monotonic() - lost_since >= args.lost_recenter
                ):
                    recentered_for_loss = True
                    if ptz.center():
                        _log_print("Visage perdu : recentrage.")
                        if stop.wait(1.2):
                            break
                        ptz.refresh_absolute()
                    else:
                        _log_print("Visage perdu : recentrage indisponible.")

                if lost_since is not None:
                    zoom.update_lost(time.monotonic() - lost_since)
                if args.preview and not show_preview(
                    zoomed_frame, None, None, object_detections,
                    target_status=banner_status,
                ):
                    break
                continue

            lost_since = None
            recentered_for_loss = False
            startup_search = False

            # Ne jamais commander plusieurs fois sur la même détection.
            if detected_now:
                x, y, w, h = tracking_target[:4]
                # Keep the existing face zoom behavior; when tracking an object,
                # its relative width is the equivalent zoom-controller input.
                zoom.update(float(w) / small.shape[1])
                raw_x = (x + w / 2 - DETECT_W / 2) / detection_zoom
                raw_y = (y + h / 2 - DETECT_H / 2) / detection_zoom

                if not has_smooth:
                    smooth_x, smooth_y = raw_x, raw_y
                    has_smooth = True
                else:
                    a = args.smooth
                    smooth_x = a * raw_x + (1 - a) * smooth_x
                    smooth_y = a * raw_y + (1 - a) * smooth_y

                # V4L2 : pan positif vers la droite,
                # tilt positif vers le haut.
                pan = axis_step(smooth_x, args.deadzone[0], args.kp_pan)
                tilt = -axis_step(smooth_y, args.deadzone[1], args.kp_tilt)

                if pan or tilt:
                    ptz.move(
                        pan, tilt, args.motor_interval, args.max_delta,
                        args.invert_pan, current_invert_tilt,
                    )

            if args.preview and not show_preview(
                zoomed_frame, last_face if not args.track_object else None,
                (smooth_x * detection_zoom, smooth_y * detection_zoom),
                object_detections, target_status=banner_status,
            ):
                break

    finally:
        _log_print("\nArrêt et libération des ressources.")
        if feeder is not None:
            feeder.stop()
        if async_object_detector is not None:
            async_object_detector.close()
        elif object_detector is not None:
            object_detector.close()
        if cam is not None:
            cam.close()
        if ptz is not None:
            ptz.close()


SETTINGS_PATH = os.path.expanduser("~/.config/follow_me/settings.json")
DEFAULT_SETTINGS = {
    "zoom_max": 3.0, "face_target": 0.25, "speed": 1.0,
    "deadzone_x": 16.0, "deadzone_y": 12.0,
    "preview": False, "invert_y": True, "invert_pan": False,
    "manual_invert_up_down": False, "manual_invert_left_right": False,
    "manual_invert_video": False, "manual_rotate_video_180": False,
    "zoom_enabled": True, "virtual_video": False, "language": "en",
    "ai_mode": "off", "ai_backend": "auto", "selected_device": "", "camera_motorized": False,
}

# --- V7 : constantes du service ---
SERVICE_NAME = "follow-me"
SERVICE_DIR = os.path.expanduser("~/.local/share/follow_me")
SERVICE_SCRIPT = os.path.join(SERVICE_DIR, "follow_me_7.py")
SERVICE_SHELL = os.path.join(SERVICE_DIR, "shell.nix")



_SETTINGS_RULES = {
    "zoom_max": (float, 1.0, 8.0), "face_target": (float, 0.10, 0.80),
    "speed": (float, 0.2, 3.0), "deadzone_x": (float, 0.0, 100.0),
    "deadzone_y": (float, 0.0, 100.0),
    "preview": (bool, None, None), "invert_y": (bool, None, None),
    "invert_pan": (bool, None, None), "manual_invert_up_down": (bool, None, None),
    "manual_invert_left_right": (bool, None, None), "manual_invert_video": (bool, None, None),
    "manual_rotate_video_180": (bool, None, None), "zoom_enabled": (bool, None, None),
    "virtual_video": (bool, None, None), "language": (str, None, None),
    "ai_mode": (str, None, None), "ai_backend": (str, None, None),
    "selected_device": (str, None, None), "camera_motorized": (bool, None, None),
}
_CLI_RULES = {
    "width": (int, 1, MAX_W), "height": (int, 1, MAX_H), "fps": (int, 1, 1000),
    "kp_pan": (float, 0.0, 100.0), "kp_tilt": (float, 0.0, 100.0),
    "deadzone": (tuple, 0.0, 100.0), "score": (float, 0.0, 1.0),
    "smooth": (float, 0.0, 1.0), "motor_interval": (float, 0.0, 10.0),
    "max_delta": (float, 0.0, 100000.0), "frame_timeout": (float, 0.0, 3600.0),
    "lost_recenter": (float, 0.0, 3600.0), "zoom_target_ratio": (float, 0.0, 1.0),
    "zoom_max": (float, 1.0, 100.0), "object_conf": (float, 0.0, 1.0),
    "zoom_step": (float, 0.0, 1000.0), "detect_every": (int, 1, 120),
}


def validate_settings(values, *, defaults=None, warn=True, include_cli=False):
    """Validate defaults, CLI-derived values and persisted settings consistently."""
    result = dict(DEFAULT_SETTINGS if defaults is None else defaults)
    if not isinstance(values, dict):
        if warn:
            _log_print("[AVERTISSEMENT] Réglages de type invalide ; valeurs par défaut utilisées.", file=sys.stderr)
        return result
    rules = dict(_SETTINGS_RULES)
    if include_cli:
        rules.update(_CLI_RULES)
    for key, value in values.items():
        if key not in rules:
            continue
        expected, low, high = rules[key]
        valid = type(value) is expected if expected in (bool, int, str, tuple) else isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))
        if expected is tuple:
            valid = isinstance(value, (tuple, list)) and len(value) == 2 and all(
                isinstance(item, (int, float)) and not isinstance(item, bool) and math.isfinite(float(item))
                and low <= float(item) <= high for item in value)
            value = tuple(value) if valid else value
        elif expected is str:
            if key == "language": valid = valid and value in ("en", "fr")
            elif key == "ai_backend": valid = valid and value in ("auto", "hailo", "nvidia", "radeon", "cpu")
            elif key == "ai_mode": valid = valid and value in ("off", "disabled", "none", "auto")
        elif expected not in (bool, int) and valid:
            valid = low <= float(value) <= high
            if key in ("score", "smooth", "object_conf", "zoom_target_ratio",
                       "max_delta", "frame_timeout"):
                valid = valid and float(value) > 0
            if key == "zoom_step":
                valid = valid and float(value) > 0
            value = float(value) if valid else value
        elif expected is int and valid:
            valid = low <= value <= high
        if valid:
            result[key] = value
        elif warn:
            _log_print(f"[AVERTISSEMENT] Valeur invalide pour {key} ; valeur par défaut conservée.", file=sys.stderr)
    return result


def load_settings(args):
    # Defaults and CLI-derived values pass through the same central validator.
    values = validate_settings(DEFAULT_SETTINGS, warn=False)
    cli_values = {
        "zoom_max": args.zoom_max, "face_target": args.zoom_target_ratio,
        "deadzone_x": args.deadzone[0], "deadzone_y": args.deadzone[1],
        "preview": bool(args.preview), "zoom_enabled": not args.no_auto_zoom,
        "invert_y": bool(args.invert_tilt), "invert_pan": bool(args.invert_pan),
        "virtual_video": bool(args.virtual_video),
        "ai_backend": getattr(args, "object_backend", "auto"),
        "selected_device": os.path.expanduser(args.device) if args.device else "",
    }
    validated_cli = validate_settings(cli_values, defaults=values, warn=True)
    # Validate camera geometry/FPS and gains through the same function too;
    # retain CLI defaults on rejected values rather than constructing unsafe settings.
    cli_defaults = {key: getattr(args, key) for key in _CLI_RULES if hasattr(args, key)}
    safe_cli_defaults = {
        "width": 640, "height": 480, "fps": 30, "kp_pan": 6.0,
        "kp_tilt": 4.5, "deadzone": (16.0, 12.0), "score": 0.5,
        "smooth": 0.6, "motor_interval": 0.06, "max_delta": 1000.0,
        "frame_timeout": 5.0, "lost_recenter": 3.0,
        "zoom_target_ratio": 0.25, "zoom_max": 3.0, "object_conf": 0.35,
        "zoom_step": 1.0, "detect_every": 2,
    }
    validated_cli_args = validate_settings(cli_defaults, defaults=safe_cli_defaults,
                                           warn=True, include_cli=True)
    for key in cli_defaults:
        setattr(args, key, validated_cli_args[key])
    if "deadzone" in validated_cli_args:
        args.deadzone = validated_cli_args["deadzone"]
    values.update({key: validated_cli[key] for key in cli_values})
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as stream:
            saved = json.load(stream)
        if isinstance(saved, dict):
            saved_subset = {key: saved[key] for key in DEFAULT_SETTINGS if key in saved}
            values = validate_settings(saved_subset, defaults=values, warn=True)
        else:
            _log_print("[AVERTISSEMENT] Réglages JSON non-object ; valeurs par défaut utilisées.", file=sys.stderr)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError) as exc:
        _log_print(f"[AVERTISSEMENT] Réglages illisibles, valeurs par défaut utilisées ({exc}).", file=sys.stderr)
    # An explicit CLI request must win over an older saved setting.
    if args.preview:
        values["preview"] = True
    if args.device:
        values["selected_device"] = os.path.expanduser(args.device)
    selected = values.get("selected_device", "")
    if not selected or not os.path.exists(selected):
        detected = list_camera_devices()
        values["selected_device"] = detected[0] if detected else ""
    if getattr(args, "object_backend", "auto") != "auto":
        values["ai_backend"] = args.object_backend
    mode = values.get("ai_mode", "off")
    values["ai_mode"] = "off" if mode in ("off", "disabled", "none", False) else "auto"
    if args.objects:
        values["ai_mode"] = "auto"
    elif args.no_tray:
        values["ai_mode"] = "off"
    return values


def save_settings(values):
    # Saving and loading share the central schema/type validator, including
    # the persisted preview bool; unknown/transient values are not serialized.
    values = validate_settings(values, warn=True)
    os.makedirs(os.path.dirname(SETTINGS_PATH), mode=0o700, exist_ok=True)
    temp_path = SETTINGS_PATH + ".tmp"
    with open(temp_path, "w", encoding="utf-8") as stream:
        json.dump(values, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    os.chmod(temp_path, 0o600)
    os.replace(temp_path, SETTINGS_PATH)


def check_startup_prerequisites(args, need_tray):
    """Contrôle modules, tray/DBus, v4l2-ctl et capacités YuNet."""
    global cv2, np
    need_virtual_video = bool(getattr(args, "virtual_video", False))
    ensure_nix_environment(need_tray=need_tray, need_gui=bool(args.preview),
                           need_virtual_video=need_virtual_video,
                           need_hailo=False)
    errors = quick_missing(need_tray=need_tray, need_gui=bool(args.preview),
                           need_virtual_video=need_virtual_video,
                           need_hailo=False)
    # pystray est facultatif : main() active le mode console si son installation échoue.
    errors = [error for error in errors if error != "module Python pystray"]
    pystray_import_failed = False
    if cv2 is None:
        try:
            import cv2 as _cv2
            cv2 = _cv2
        except ImportError:
            pass
    if np is None:
        try:
            import numpy as _np
            np = _np
        except ImportError:
            pass
    # Probe installation after the possible nix-shell re-exec, without loading GUI modules.
    if need_tray:
        # Check installation without importing pystray: importing its GTK 3
        # backend in this GTK 4 process is intentionally avoided.
        try:
            if importlib.util.find_spec("pystray") is None:
                raise ImportError("module introuvable")
        except Exception as exc:
            pystray_import_failed = True
            errors.append(f"module Python pystray : {exc}")
        try:
            __import__("PIL")
        except Exception as exc:
            errors.append(f"module Python Pillow : {exc}")
    if need_tray and not pystray_import_failed:
        available, detail = tray_environment_status()
        _log_print(f"Diagnostic StatusNotifier : {'[OK]' if available else '[AVERTISSEMENT]'} {detail}.")
        if not available:
            # A desktop may expose tray icons without KDE's StatusNotifier
            # watcher, or may not publish the watcher until an icon is started.
            # Keep this diagnostic non-fatal; the isolated backend is the final test.
            _log_print(f"Avertissement tray : {detail}.", file=sys.stderr)
    optional_tray_errors = ("module Python pystray", "module Python Pillow")
    tray_dependency_errors = [error for error in errors
                              if error.startswith(optional_tray_errors)]
    if need_tray and tray_dependency_errors:
        if is_debian_like():
            _log_print("Le tray nécessite pystray et Pillow.", file=sys.stderr)
            offer_apt_install(tray_dependency_errors)
        # Tray is optional; continue with the existing console mode if its
        # Python dependencies are unavailable rather than blocking camera use.
        errors = [error for error in errors
                  if not error.startswith(optional_tray_errors)]
    fatal_errors = [error for error in errors
                    if not error.startswith("module Python pystray : ")]
    if fatal_errors:
        errors = fatal_errors
        if is_nixos() and os.environ.get("FOLLOW_ME_IN_NIX_SHELL"):
            advice = "Vérifiez l'installation Nix : opencv4, GTK 4, numpy, pystray, pillow et v4l-utils."
        elif is_nixos():
            advice = "Impossible de démarrer nix-shell automatiquement ; installez opencv4, GTK 4, numpy, pystray, pillow et v4l-utils."
        elif is_debian_like():
            advice = ("Sur une distribution Debian-like, installez au besoin : "
                      "sudo apt install python3-opencv python3-numpy v4l-utils "
                      "ffmpeg python3-pil "
                      "python3-pystray python3-gi gir1.2-gtk-4.0 "
                      ". Une version récente d'OpenCV avec FaceDetectorYN est nécessaire ; "
                      "le script n'installe pas de paquets automatiquement.")
        else:
            advice = ("Installez OpenCV récent avec YuNet, numpy, v4l-utils et, "
                      "pour le tray, pystray/Pillow. Les commandes externes "
                      "doivent être accessibles dans PATH.")
        offer_apt_install(errors)
        raise RuntimeError("Prérequis manquants : " + ", ".join(errors) + ". " + advice)
    _log_print("Vérification des prérequis : modules requis et v4l2-ctl disponibles.")


def reset_from_menu(device):
    """Reset matériel équivalent à la commande v4l2-ctl attendue."""
    target = device
    if not target:
        paths = sorted(glob.glob("/dev/v4l/by-id/*-video-index*"))
        if len(paths) != 1:
            raise RuntimeError("Choisissez --device si plusieurs nœuds caméra sont présents.")
        target = paths[0]
    result = subprocess.run([require_command("v4l2-ctl"), "-d", target,
                             "--set-ctrl=pan_reset=1,tilt_reset=1"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, timeout=10)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Le reset pan/tilt a échoué.")
    _log_print("Reset pan/tilt envoyé.")


class DoubleValue:
    def __init__(self, value=0): self.value=float(value); self.listeners=[]
    def get(self): return self.value
    def set(self,value):
        try: self.value=float(value)
        except (TypeError,ValueError): self.value=str(value)
        for callback in self.listeners: callback(self.value)
    def connect(self, callback): self.listeners.append(callback)

class StringValue(DoubleValue):
    def __init__(self,value=""): self.value=str(value); self.listeners=[]
    def set(self,value):
        self.value=str(value)
        for callback in self.listeners: callback(self.value)

class BooleanValue(DoubleValue):
    def __init__(self,value=False): self.value=bool(value); self.listeners=[]
    def set(self,value):
        self.value=bool(value)
        for callback in self.listeners: callback(self.value)

class GtkWidget:
    Error=RuntimeError
    def __init__(self,w): self.w=w; self.children=[]; self.parent=None
    def __getattr__(self,n): return getattr(self.w,n)
    def configure(self,**kw):
        for k,v in kw.items():
            if k=="text" and hasattr(self.w,"set_label"): self.w.set_label(str(v))
            elif k=="state": self.w.set_sensitive(v not in ("disabled",False))
            elif k=="values" and hasattr(self,"set_values"): self.set_values(v)
            elif k=="image" and hasattr(self.w,"set_paintable"): self.w.set_paintable(v)
            elif k=="text" and hasattr(self.w,"set_text"): self.w.set_text(str(v))
            elif k=="command": self.command=v
    config=configure
    def cget(self,key):
        if key=="values": return getattr(self,"values",[])
        return self.w.get_label() if key=="text" and hasattr(self.w,"get_label") else None
    def grid(self,row=0,column=0,columnspan=1,rowspan=1,sticky="",**kw):
        parent=self.parent
        parent.w.attach(self.w,column,row,columnspan,rowspan)
        if "e" in sticky or "w" in sticky: self.w.set_hexpand(True)
        if "n" in sticky or "s" in sticky: self.w.set_vexpand(True)
        self.w.set_halign(Gtk.Align.FILL if "w" in sticky or "e" in sticky else Gtk.Align.CENTER)
        self.w.set_valign(Gtk.Align.FILL if "n" in sticky or "s" in sticky else Gtk.Align.CENTER)
    def pack(self,fill=None,expand=False,side=None,padx=0,pady=0,**kw):
        self.parent.w.append(self.w)
        if fill in ("both","x"): self.w.set_hexpand(True)
        if fill in ("both","y"): self.w.set_vexpand(True)
        if expand: self.w.set_hexpand(True); self.w.set_vexpand(True)
        if padx or pady: self.w.set_margin_start(int(padx if isinstance(padx,(int,float)) else 0)); self.w.set_margin_top(int(pady if isinstance(pady,(int,float)) else 0))
    def bind(self,event,callback):
        if event in ("<ButtonPress-1>","<ButtonRelease-1>","<Leave>"):
            if event=="<Leave>":
                c=Gtk.EventControllerMotion.new(); c.connect("leave",lambda *_: callback(None)); self.w.add_controller(c)
            else:
                g=Gtk.GestureClick.new(); g.connect("pressed" if event=="<ButtonPress-1>" else "released",lambda *_: callback(None)); self.w.add_controller(g)
        return None
    def exists(self): return self.w.get_root() is not None or self.w.get_visible()
    def is_visible(self): return self.w.get_visible()
    def screen_width(self): return 1280
    def screen_height(self): return 800

class GridWidget(GtkWidget):
    def __init__(self,w): super().__init__(w); self.parent=None
    def columnconfigure(self,col,weight=0): pass
class BoxWidget(GtkWidget):
    def __init__(self,w): super().__init__(w); self.parent=None
class WindowWidget(GtkWidget):
    """Small Tk-shaped window API backed only by GTK 4 calls."""
    def __init__(self,w,app=None):
        super().__init__(w)
        self.app=app
        self._close=None
        initial_resizable=bool(w.get_resizable())
        self._resizable_axes=[initial_resizable,initial_resizable]
        self._tk_attributes={}

    def title(self,text):
        self.w.set_title(str(text))

    def geometry(self,spec=None):
        # GTK 4 deliberately has no window-position API. Honor Tk's WxH size
        # portion with GTK's supported default-size request and ignore offsets.
        if spec is None:
            width,height=self.w.get_default_size()
            return f"{width}x{height}"
        match=re.match(r"^\s*(\d+)x(\d+)(?:[+-]\d+)?(?:[+-]\d+)?\s*$",str(spec))
        if not match:
            raise ValueError(f"Invalid geometry specification: {spec!r}")
        self.w.set_default_size(int(match.group(1)),int(match.group(2)))

    def resizable(self,width=None,height=None):
        if width is None and height is None:
            return tuple(self._resizable_axes)
        # With one positional value, Tk-style callers generally intend that
        # setting for both axes; GTK exposes only one overall resize switch.
        if height is None: height=width
        if width is None: width=height
        self._resizable_axes=[bool(width),bool(height)]
        self.w.set_resizable(bool(width or height))

    def minsize(self,width=None,height=None):
        current_width,current_height=self.w.get_size_request()
        width=current_width if width is None else int(width)
        height=current_height if height is None else int(height)
        self.w.set_size_request(width,height)

    def attributes(self,*args,**kwargs):
        # GTK 4 has no generic Tk-style attributes() method. Map the directly
        # supported window flags; retain other values for query compatibility.
        if len(args)==0 and not kwargs:
            return dict(self._tk_attributes)
        if len(args)==1 and isinstance(args[0],str):
            return self._tk_attributes.get(args[0])
        if len(args)==2 and isinstance(args[0],str):
            options={args[0]:args[1]}
        elif len(args)==0:
            options=kwargs
        else:
            raise TypeError("attributes expects no arguments, an option query, or option/value pairs")
        for name,value in options.items():
            normalized=name.lstrip("-").replace("_","").lower()
            if normalized=="modal": self.w.set_modal(bool(value))
            elif normalized=="decorated": self.w.set_decorated(bool(value))
            elif normalized=="resizable": self.resizable(value,value)
            self._tk_attributes[name]=value
        return None

    def protocol(self,_event,callback):
        self._close=callback
        def close(*_):
            callback()
            return True
        self.w.connect("close-request",close)

    def withdraw(self): self.w.set_visible(False)
    def deiconify(self): self.w.set_visible(True); self.w.present()
    def lift(self): self.w.present()
    def destroy(self): self.w.close()
    def focus_set(self): self.w.present()
    def quit(self):
        if self.app is not None: self.app.quit()
    def run_loop(self):
        self.app.hold()
        try: self.app.run([])
        finally: self.app.release()
    def after(self,ms,callback,*args):
        # GLib calls callbacks without user arguments; adapt Tk's after API.
        def invoke_once():
            callback(*args)
            return GLib.SOURCE_REMOVE
        return GLib.timeout_add(max(0,int(ms)),invoke_once)
    def after_cancel(self,ident): GLib.source_remove(ident)
    def bind(self,event,callback):
        if event.startswith("<Key"):
            ctl=Gtk.EventControllerKey.new()
            if "Release" in event:
                ctl.connect("key-released",lambda _c,key,*a: callback(None) if key in _key_for_event(event) else None)
            else:
                ctl.connect("key-pressed",lambda _c,key,*a: (callback(None) or False) if key in _key_for_event(event) else False)
            self.w.add_controller(ctl)
    def exists(self): return self.w.get_visible()
    def is_visible(self): return self.w.get_visible()

class ComboWidget(GtkWidget):
    def __init__(self,parent,variable,values=(),state="readonly",width=20):
        self.values=[]; self.variable=variable; self.model=Gtk.StringList.new([]); self.w=Gtk.DropDown.new(self.model,None); super().__init__(self.w)
        self.parent=parent; self.set_values(values); self.w.connect("notify::selected",self._changed)
        if variable: variable.connect(self._set_from_var)
    def set_values(self,values):
        self.values=list(values); self.model.splice(0,self.model.get_n_items(),self.values)
        if self.variable and self.variable.get() in self.values: self.w.set_selected(self.values.index(self.variable.get()))
    def _changed(self,*_):
        i=self.w.get_selected()
        if i<len(self.values) and self.variable: self.variable.set(self.values[i])
    def _set_from_var(self,v):
        if v in self.values: self.w.set_selected(self.values.index(v))
    def bind(self,event,callback): self.w.connect("notify::selected",lambda *_: callback(None))
    def configure(self,**kw):
        if "values" in kw: self.set_values(kw["values"])
        if "state" in kw: self.w.set_sensitive(kw["state"]!="disabled")
    def cget(self,key): return self.values if key=="values" else None
    def get(self): return self.variable.get() if self.variable else ""

def _set_picture_contain(picture):
    """Use the non-deprecated GTK 4 aspect-fit API where it is available."""
    if hasattr(picture, "set_content_fit") and hasattr(Gtk, "ContentFit"):
        picture.set_content_fit(Gtk.ContentFit.CONTAIN)
    else:
        picture.set_keep_aspect_ratio(True)


class PreviewWidget(GtkWidget):
    def __init__(self,parent):
        pic=Gtk.Picture.new(); _set_picture_contain(pic); pic.set_size_request(640,360); pic.set_hexpand(True); pic.set_vexpand(True)
        super().__init__(pic); self.parent=parent; self.placeholder=None
    def pack(self,**kw):
        # PreviewWidget is packed into a GTK Box (Gtk.Box.append), not a
        # Gtk.Window (which alone exposes set_child in GTK 4).
        self.parent.w.append(self.w)
    def configure(self,**kw):
        if "image" in kw: self.w.set_paintable(kw["image"])
        if "text" in kw and kw["text"]: pass
    def exists(self): return True

class GtkUI:
    Error=RuntimeError
    def __init__(self,app): self.app=app; self.Error=RuntimeError; self._active_outer=None
    def ApplicationWindow(self): return WindowWidget(Gtk.ApplicationWindow(application=self.app),self.app)
    def Window(self): return WindowWidget(Gtk.ApplicationWindow(application=self.app),self.app)
    def Box(self,orient="vertical",spacing=0,**kw): return BoxWidget(Gtk.Box(orientation=Gtk.Orientation.VERTICAL if orient!="horizontal" else Gtk.Orientation.HORIZONTAL,spacing=spacing))
    def Frame(self,padx=0,pady=0,**kw):
        w=Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=8); w.set_margin_start(padx); w.set_margin_end(padx); w.set_margin_top(pady); w.set_margin_bottom(pady); return BoxWidget(w)
    def LabelFrame(self,text="",padx=0,pady=0,**kw):
        f=Gtk.Frame(label=text); g=Gtk.Grid(column_spacing=8,row_spacing=4); g.set_margin_start(padx); g.set_margin_end(padx); g.set_margin_top(pady); g.set_margin_bottom(pady); f.set_child(g); a=GridWidget(g); a.parent=self._active_outer; a.container=f; return a
    def Label(self,parent,text="",font=None,**kw):
        w=Gtk.Label(label=text); w.set_xalign(0); a=GtkWidget(w); a.parent=parent
        if font: w.add_css_class("title-3")
        return a
    def Button(self,parent,text="",command=None,**kw):
        w=Gtk.Button(label=text); a=GtkWidget(w); a.parent=parent
        if command: w.connect("clicked",lambda *_: command())
        return a
    def Scale(self,parent,variable,from_,to,resolution=1,orient="horizontal",length=None,**kw):
        w=Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL,float(from_),float(to),float(resolution)); w.set_draw_value(True); w.set_hexpand(True); w.set_size_request(length or -1,-1); w.set_value(variable.get()); w.connect("value-changed",lambda scale: variable.set(scale.get_value())); variable.connect(lambda v:w.set_value(float(v))); a=GtkWidget(w); a.parent=parent; return a
    def Radiobutton(self,parent,text,variable,value,**kw):
        w=Gtk.CheckButton.new_with_label(text); group=getattr(variable,"_radio",None)
        if group: w.set_group(group)
        else: variable._radio=w
        w.set_active(variable.get()==value); w.connect("toggled",lambda b: variable.set(value) if b.get_active() else None); variable.connect(lambda v:w.set_active(v==value)); a=GtkWidget(w); a.parent=parent; return a
    def Checkbutton(self,parent,text,variable,command=None,**kw):
        w=Gtk.CheckButton.new_with_label(text); w.set_active(bool(variable.get())); w.connect("toggled",lambda b: (variable.set(b.get_active()), command() if command else None)); variable.connect(lambda v:w.set_active(bool(v))); a=GtkWidget(w); a.parent=parent; return a
    def Combobox(self,parent,textvariable,values=(),**kw): return ComboWidget(parent,textvariable,values,**kw)
    def OptionMenu(self,parent,variable,*values): return self.Combobox(parent,variable,values)
    def grid(self,parent):
        g=Gtk.Grid(column_spacing=8,row_spacing=4); a=GridWidget(g); a.parent=parent
        if isinstance(parent,WindowWidget): parent.w.set_child(g)
        return a
    def Notebook(self): return Gtk.Notebook()
    def preview(self,parent): return PreviewWidget(parent)

def _key_for_event(event):
    _,_G=require_gtk4()
    keys={"<Up>":_G.KEY_Up,"<Down>":_G.KEY_Down,"<Left>":_G.KEY_Left,"<Right>":_G.KEY_Right,"<w>":_G.KEY_w,"<a>":_G.KEY_a,"<s>":_G.KEY_s,"<d>":_G.KEY_d}
    key=event.replace("<KeyRelease-", "<").replace("<KeyPress-", "<")
    if not key.endswith(">"):
        key += ">"
    return {keys.get(key,-1)}

class TrayApplication(LifecycleMixin):
    """GTK runs on the main thread; tracking and tray icon use workers."""
    def __init__(self, args, settings):
        # Set shutdown state before constructing callbacks, application windows,
        # or scheduling any GLib source.
        self._set_lifecycle(LifecycleState.STARTING)
        self._closing = False
        global Gtk, Gdk, GLib, Gio
        Gtk, Gdk = require_gtk4()
        from gi.repository import GLib, Gio
        app_id="org.mammouth.FollowMe"
        self.gtk_app=Gtk.Application(application_id=app_id, flags=Gio.ApplicationFlags.NON_UNIQUE)
        # GApplication requires an activate handler; a hidden tray app has no
        # activation window to present, but must still handle activation.
        self.gtk_app.connect("activate", self._on_activate)
        self.gtk_app.register(None)
        self.ui=GtkUI(self.gtk_app)
        # pystray's AppIndicator implementation loads GTK 3 through GI. Keep
        # it in its own process so it cannot pin/conflict with this GTK 4 app.
        from PIL import Image, ImageDraw
        self.Image=Image; self.ImageDraw=ImageDraw
        self.preview_available=True; self.args=args
        self.shared={"lock":threading.Lock(),"values":settings}; self.commands=queue.Queue()
        self.worker=None; self.worker_stop=None; self.manual_window=None; self.manual_buttons=[]
        self.tracking_commands = queue.Queue()
        self.manual_status=None; self.manual_thread=None; self.manual_stop=None; self.manual_commands=None
        self.manual_status_queue=queue.Queue(); self.manual_detect_button=None; self.manual_vars={}
        self._ai_start_pending=None; self.ai_mode="auto" if args.objects else settings.get("ai_mode","off")
        self.ai_mode="off" if self.ai_mode=="off" else "auto"
        if self.ai_mode!=settings.get("ai_mode","off"): settings["ai_mode"]=self.ai_mode
        self.ai_tray_item=None; self._manual_pending=False; self._tracking_pending=False
        self._last_tracking_state=False; self._worker_args=None; self._camera_restart_tracking=False
        self._camera_restart_manual=False; self._last_motorized_state=None
        self.closed=threading.Event(); self.tray_failed=False; self.tray_process=None
        self.root=self.ui.ApplicationWindow(); self.root.title(tr("settings_title")); self.root.resizable(True,True)
        self.root.w.set_default_size(720,620)
        self.root.protocol("WM_DELETE_WINDOW",self.hide_settings); self.root.withdraw()
        # Preview is a persisted preference; an explicit CLI request still wins.
        self._preview_requested=bool(settings.get("preview", args.preview))
        if args.preview:
            self._preview_requested=True
        with self.shared["lock"]:
            self.shared["values"]["preview"]=self._preview_requested
            settings["preview"]=self._preview_requested
        self.preview_window=self.ui.Window(); self.preview_window.protocol("WM_DELETE_WINDOW",self._hide_preview)
        self.preview_window.title(tr("preview_title")); self.preview_window.resizable(True,True)
        self.preview_window.w.set_default_size(800,500)
        box=self.ui.Box(); self.preview_window.w.set_child(box.w)
        self.preview_label=self.ui.preview(box); self.preview_label.w.set_size_request(640,360); self.preview_label.w.set_hexpand(True); self.preview_label.w.set_vexpand(True); self.preview_label.pack()
        self.preview_texture=None
        preview_on_start=self._preview_requested
        if preview_on_start: self.preview_window.deiconify()
        self._preview_requested=False
        self.vars={}; self._build_settings()
        self._set_lifecycle(LifecycleState.RUNNING)

    def _on_activate(self, _application):
        """Handle GApplication activation while keeping the tray settings hidden."""
        return None

    def _build_settings(self):
        # Keep the notebook and dialog actions in distinct containers: the
        # persistent action row sits above the expanding notebook area.
        self.settings_layout = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.root.w.set_child(self.settings_layout)
        # Dedicated action band appears above the notebook tabs. Keep its
        # action row centered in both axes rather than distributing buttons
        # across the full width of the band.
        self.buttons_frame=Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,spacing=8)
        self.buttons_frame.set_hexpand(True)
        self.settings_layout.append(self.buttons_frame)
        self.buttons_row=Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,spacing=8)
        self.buttons_row.set_halign(Gtk.Align.CENTER)
        self.buttons_row.set_valign(Gtk.Align.CENTER)
        self.buttons_frame.append(self.buttons_row)
        self.apply_button=self.ui.Button(BoxWidget(self.buttons_row),"Appliqué",self.apply_settings_without_saving)
        self.apply_button.pack(side="left")
        self.save_button=self.ui.Button(BoxWidget(self.buttons_row),tr("save"),self.apply_settings)
        self.save_button.pack(side="left")
        self.close_button=self.ui.Button(BoxWidget(self.buttons_row),tr("close"),self.hide_settings)
        self.close_button.pack(side="left")
        self.notebook_frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.notebook_frame.set_hexpand(True); self.notebook_frame.set_vexpand(True)
        self.settings_layout.append(self.notebook_frame)
        self.notebook = self.ui.Notebook()
        self.notebook.set_hexpand(True); self.notebook.set_vexpand(True)
        self.notebook_frame.append(self.notebook)
        with self.shared["lock"]:
            values=dict(self.shared["values"])

        def page(title_key):
            content=Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            content.set_margin_start(16); content.set_margin_end(16)
            content.set_margin_top(14); content.set_margin_bottom(14)
            self.notebook.append_page(content, Gtk.Label(label=tr(title_key)))
            return content

        def section(parent, title):
            frame=Gtk.Frame(label=title)
            grid=Gtk.Grid(column_spacing=12,row_spacing=8)
            grid.set_margin_start(12); grid.set_margin_end(12)
            grid.set_margin_top(10); grid.set_margin_bottom(10)
            grid.set_hexpand(True); frame.set_child(grid); parent.append(frame)
            wrapper=GridWidget(grid); wrapper.parent=parent
            return wrapper

        system=page("system_tab")
        video_page=page("video_tab")
        options_frame=section(video_page,tr("options_section"))
        image_frame=section(video_page,tr("image_control_section"))
        self.ui.Label(options_frame,tr("camera_device")).grid(row=0,column=0,sticky="w")
        available=list_camera_devices(); current=values.get("selected_device") or self.args.device
        if current and current not in available and os.path.exists(current): available.insert(0,current)
        self.camera_var=StringValue(current or (available[0] if available else ""))
        self.camera_combo=self.ui.Combobox(options_frame,self.camera_var,available,state="readonly" if available else "disabled",width=32)
        self.camera_combo.grid(row=0,column=1,sticky="ew")
        self.camera_combo.bind("changed",self._camera_selection_changed)
        self.vars["preview"]=BooleanValue(bool(values.get("preview",False)))
        self.preview_checkbox=self.ui.Checkbutton(options_frame,tr("preview_video"),self.vars["preview"],self._preview_setting_changed)
        self.preview_checkbox.grid(row=1,column=0,columnspan=2,sticky="w")
        self.vars["zoom_enabled"]=BooleanValue(bool(values.get("zoom_enabled",True)))
        self.zoom_checkbox=self.ui.Checkbutton(options_frame,tr("zoom_enabled"),self.vars["zoom_enabled"])
        self.zoom_checkbox.grid(row=2,column=0,columnspan=2,sticky="w")
        for row,(key,label_key) in enumerate((("invert_y","invert_tilt"),("invert_pan","invert_pan"))):
            var=BooleanValue(values.get(key,False)); self.vars[key]=var
            self.ui.Checkbutton(image_frame,tr(label_key),var).grid(row=row,column=0,columnspan=2,sticky="w")
        with self.shared["lock"]:
            manual_settings=dict(self.shared["values"])
        for row,(key,label_key) in enumerate((("manual_invert_video","manual_invert_video"),
                ("manual_rotate_video_180","manual_rotate_video_180")),start=2):
            var=BooleanValue(bool(manual_settings.get(key,False)))
            self.manual_vars[key]=var
            self.ui.Checkbutton(image_frame,tr(label_key),var,
                                lambda setting=key:self._manual_setting_changed(setting)).grid(
                                    row=row,column=0,columnspan=2,sticky="w")
        service=section(system,tr("service_section"))
        service_buttons=Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,spacing=8)
        service.attach(service_buttons, 0, 0, 1, 1)
        self.ui.Button(BoxWidget(service_buttons),tr("install_service_button"),
                       self._install_follow_me_service).pack(side="left")
        self.ui.Button(BoxWidget(service_buttons),tr("uninstall_service_button"),
                       self._uninstall_follow_me_service).pack(side="left")
        language=section(system,tr("language"))
        self.ui.Label(language,tr("language")).grid(row=0,column=0,sticky="w")
        lang=StringValue(values.get("language","en")); self.vars["language"]=lang
        self.ui.OptionMenu(language,lang,"en","fr").grid(row=0,column=1,sticky="w")
        tracking_page=page("tracking_tab")
        tracking=section(tracking_page,tr("tracking_section"))
        specs=[("zoom_max","max_zoom",1.,8.,.1),("face_target","face_target",.10,.80,.01),
               ("speed","tracking_speed",.2,3.,.05),("deadzone_x","deadzone_x",0,100,1),
               ("deadzone_y","deadzone_y",0,100,1)]
        self.tracking_controls=[]
        for row,(key,label_key,low,high,res) in enumerate(specs):
            self.ui.Label(tracking,tr(label_key)).grid(row=row,column=0,sticky="w")
            var=DoubleValue(value=values[key]); self.vars[key]=var
            control=self.ui.Scale(tracking,var,low,high,resolution=res,length=250)
            control.grid(row=row,column=1,sticky="ew"); self.tracking_controls.append(control)

        ai_page=page("ai_tab")
        detection=section(ai_page,tr("ai_section"))
        self._ai_radios=[]; self.ai_mode_var=StringValue(self.ai_mode)
        for row,(value,label_key) in enumerate((("off","ai_mode_off"),("auto","ai_mode_auto"))):
            rb=self.ui.Radiobutton(detection,tr(label_key),self.ai_mode_var,value)
            rb.grid(row=row,column=0,columnspan=2,sticky="w"); self._ai_radios.append(rb)
        self.vars["ai_mode"]=self.ai_mode_var
        self.ui.Label(detection,tr("ai_backend")).grid(row=2,column=0,sticky="w")
        self.ai_backend_var=StringValue(values.get("ai_backend","auto"))
        self.ai_backend_combo=self.ui.Combobox(detection,self.ai_backend_var,(),state="readonly",width=32)
        self.ai_backend_combo.grid(row=2,column=1,sticky="ew")
        self.ai_backend_combo.bind("changed",self._ai_backend_selection_changed)
        self.ai_backend_status = self.ui.Label(detection, "")
        self.ai_backend_status.grid(row=3,column=0,columnspan=2,sticky="w")
        self._refresh_ai_backend_list()

        self.vars["virtual_video"]=BooleanValue(values.get("virtual_video",False))
        self.ui.Checkbutton(options_frame,tr("virtual_video"),self.vars["virtual_video"]).grid(row=3,column=0,columnspan=2,sticky="w")
        self._build_manual_page()
        self.notebook.reorder_child(self.manual_page,1)
        self.notebook.connect("switch-page", self._on_tab_changed)

        self._probe_selected_camera()

    def _build_manual_page(self):
        self.manual_page=Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=10)
        self.manual_page.set_margin_start(16); self.manual_page.set_margin_end(16)
        self.manual_page.set_margin_top(14); self.manual_page.set_margin_bottom(14)
        self.notebook.append_page(self.manual_page,Gtk.Label(label=tr("ptz_tab")))
        self.manual_window=self.root
        self.manual_status=self.ui.Label(BoxWidget(self.manual_page),tr("camera_connecting"))
        self.manual_status.pack(pady=3)
        self.ui.Label(BoxWidget(self.manual_page),tr("hold_direction")).pack(pady=3)
        # Centered, homogeneous 3x3 D-pad. The worker repeats the selected
        # direction until release, using the existing PTZ command queue.
        dpad=Gtk.Grid(column_spacing=6,row_spacing=6)
        dpad.set_column_homogeneous(True); dpad.set_row_homogeneous(True)
        dpad.set_halign(Gtk.Align.CENTER); dpad.set_size_request(270,210)
        self.manual_page.append(dpad)
        self.manual_buttons=[]
        directions=((0,0,"↖",-1,1),(1,0,"↑",0,1),(2,0,"↗",1,1),
                    (0,1,"←",-1,0),(1,1,"⌂",0,0),(2,1,"→",1,0),
                    (0,2,"↙",-1,-1),(1,2,"↓",0,-1),(2,2,"↘",1,-1))
        for col,row,text,pan,tilt in directions:
            if col==1 and row==1:
                button=self.ui.Button(None,tr("center"),lambda:self._manual_press(0,0,center=True))
                button.w.set_tooltip_text(tr("center"))
                button.w.set_size_request(82,62)
                button.grid_in=dpad
                dpad.attach(button.w,col,row,1,1)
            else:
                # The gesture controllers below own press/release; a Button
                # clicked callback here would restart motion after release.
                button=self.ui.Button(None,text)
                button.w.set_tooltip_text(tr("direction_tooltip",direction=text))
                button.w.set_size_request(82,62)
                dpad.attach(button.w,col,row,1,1)
                button.bind("<ButtonPress-1>",lambda _e,p=pan,t=tilt:self._manual_press(p,t))
                button.bind("<ButtonRelease-1>",lambda _e:self._manual_press(0,0))
                button.bind("<Leave>",lambda _e:self._manual_press(0,0))
            self.manual_buttons.append(button)
        controls=Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,spacing=8)
        controls.set_halign(Gtk.Align.CENTER); self.manual_page.append(controls)
        reset=self.ui.Button(BoxWidget(controls),tr("reset_camera"),self._reset_camera)
        reset.pack(); self.manual_buttons.append(reset)
        with self.shared["lock"]:
            manual_settings=dict(self.shared["values"])
        for row,(key,label_key) in enumerate((("manual_invert_up_down","manual_invert_up_down"),
                ("manual_invert_left_right","manual_invert_left_right")),start=0):
            var=BooleanValue(bool(manual_settings.get(key,False)))
            self.manual_vars[key]=var
            idget=self.ui.Checkbutton(BoxWidget(self.manual_page),tr(label_key),var,
                                       lambda setting=key:self._manual_setting_changed(setting))
            idget.pack()
        self.manual_detect_button=self.ui.Button(BoxWidget(controls),tr("manual_detect"),self._manual_detect_once)
        self.manual_detect_button.pack(); self.manual_buttons.append(self.manual_detect_button)
        for key,pan,tilt in (("<Up>",0,1),("<w>",0,1),("<Down>",0,-1),("<s>",0,-1),
                ("<Left>",-1,0),("<a>",-1,0),("<Right>",1,0),("<d>",1,0)):
            self.root.bind("<KeyPress-"+key[1:],lambda _e,p=pan,t=tilt:self._manual_press(p,t))
            self.root.bind("<KeyRelease-"+key[1:],lambda _e:self._manual_press(0,0))

    def _on_tab_changed(self, _notebook, _page, page_num):
        if page_num == 1:
            self._activate_manual_controls()
        elif self.manual_thread is not None and self.manual_thread.is_alive():
            self._stop_manual(close_window=False)

    def _activate_manual_controls(self):
        if self.manual_thread is not None and self.manual_thread.is_alive():
            return
        self._manual_pending=True; self._tracking_pending=False
        if self._tracking_is_active():
            self._stop_tracking(); self.manual_status.configure(text=tr("stopping_tracking"))
        self._advance_modes()

    def _refresh_ai_backend_list(self):
        """Refresh available accelerator choices without making hardware mandatory."""
        backend_ids = available_object_backends()
        radeon_reason = radeon_opencl_unavailable_reason()
        if hasattr(self, "ai_backend_status"):
            self.ai_backend_status.configure(
                text=(f"AMD Radeon unavailable: {radeon_reason}" if radeon_reason else ""))
        labels = {
            "auto": tr("ai_backend_auto"), "hailo": tr("ai_backend_hailo"),
            "nvidia": tr("ai_backend_nvidia"), "radeon": tr("ai_backend_radeon"),
            "cpu": tr("ai_backend_cpu"),
        }
        choices = ["auto"] + backend_ids + ["cpu"]
        # De-duplicate and retain a saved preference even if hardware is absent;
        # detector construction then reports the issue and falls back safely.
        choices = list(dict.fromkeys(choices))
        current = self.ai_backend_var.get()
        # The variable normally contains a localized display label; tolerate a
        # stable backend ID as input for settings loaded from older versions.
        current_id = current if current in labels else None
        if current_id is None:
            current_id = next((key for key, label in labels.items() if label == current), None)
        if current_id is None:
            current_id = "auto"
        # Keep the selector limited to hardware detected now plus safe automatic
        # and CPU choices; an unavailable persisted preference falls back to auto.
        if current_id not in choices:
            current_id = "auto"
        self._ai_backend_labels = labels
        self._ai_backend_ids_by_label = {labels[item]: item for item in choices}
        self.ai_backend_combo.configure(
            values=[labels[item] for item in choices],
            state="readonly" if len(choices) > 1 else "disabled")
        current = current_id if current_id in choices else "auto"
        self.ai_backend_var.set(labels[current])

    def _ai_backend_selection_changed(self, _event=None):
        """Store the backend choice; it takes effect when settings are applied."""
        selected = self._ai_backend_ids_by_label.get(self.ai_backend_var.get(), "auto")
        self.ai_backend_var.set(self._ai_backend_labels.get(selected, self._ai_backend_labels["auto"]))

    def _refresh_camera_list(self):
        """Refresh the dropdown when opened, so newly attached cameras appear."""
        devices = list_camera_devices()
        selected = self.camera_var.get()
        if selected and os.path.exists(selected) and selected not in devices:
            devices.insert(0, selected)
        self.camera_combo.configure(values=devices,
                                     state="readonly" if devices else "disabled")

    def _probe_selected_camera(self):
        """Detect PTZ controls for the selected camera without retaining its fd."""
        device = self.camera_var.get().strip()
        if not device or not os.path.exists(device):
            return
        camera = None
        try:
            camera = PTZCamera(device)
            motorized = bool(camera.motorized)
            with self.shared["lock"]:
                self.shared["values"]["camera_motorized"] = motorized
            self._update_motorized_controls(motorized)
        except (OSError, RuntimeError) as exc:
            _log_print(f"Détection des contrôles PTZ impossible sur {device} : {exc}", file=sys.stderr)
        finally:
            if camera is not None:
                camera.close()

    def _show_message(self, title, message, error=False):
        dialog=Gtk.MessageDialog(transient_for=self.root.w,modal=True,message_type=Gtk.MessageType.ERROR if error else Gtk.MessageType.INFO,buttons=Gtk.ButtonsType.OK,text=str(title))
        dialog.set_secondary_text(str(message)); dialog.connect("response",lambda d,*_:d.destroy()); dialog.present()

    def _install_follow_me_service(self):
        try:
            install_service(self.args)
        except Exception as exc:
            self._show_message(tr("app_name"), tr("service_error", error=exc), True)
            return
        self._show_message(tr("app_name"), tr("service_installed"))

    def _uninstall_follow_me_service(self):
        try:
            uninstall_service()
        except Exception as exc:
            self._show_message(tr("app_name"), tr("service_error", error=exc), True)
            return
        self._show_message(tr("app_name"), tr("service_uninstalled"))

    def _camera_selection_changed(self, _event=None):
        """Persist the selected node and restart active camera workers cleanly."""
        device = self.camera_var.get().strip()
        if not device or not os.path.exists(device):
            return
        with self.shared["lock"]:
            self.shared["values"]["selected_device"] = device
            snapshot = dict(self.shared["values"])
        try:
            save_settings(snapshot)
        except OSError as exc:
            self._show_message(tr("app_name"), tr("save_error", error=exc), True)
            return
        self.args.device = device
        # The one-slot queue may still contain the final image from the old
        # camera. Remove it before the new worker starts publishing frames.
        try:
            while True:
                PREVIEW_QUEUE.get_nowait()
        except queue.Empty:
            pass
        with self.shared["lock"]:
            self.shared["values"]["camera_motorized"] = None
        self._last_motorized_state = None
        tracking_active = self._tracking_is_active()
        manual_active = self.manual_thread is not None and self.manual_thread.is_alive()
        if tracking_active:
            self._camera_restart_tracking = True
            self._stop_tracking()
        if manual_active:
            self._camera_restart_manual = True
            self._stop_manual(close_window=False)
        if not tracking_active and not manual_active:
            self._probe_selected_camera()
            with self.shared["lock"]:
                preview_enabled = bool(self.shared["values"].get("preview", False))
            if preview_enabled:
                # A camera change must also recover a preview worker that had
                # already exited (e.g. the old node was unplugged).
                self._start_tracking()
        _log_print(f"Caméra sélectionnée : {device}")

    def _update_motorized_controls(self, motorized):
        """Reflect the active camera's PTZ capabilities in GTK controls."""
        if motorized is None or motorized == self._last_motorized_state:
            return
        self._last_motorized_state = motorized
        state = "normal" if motorized else "disabled"
        for widget in self._ai_radios + self.tracking_controls:
            try:
                widget.configure(state=state)
            except self.ui.Error:
                pass
        # Auto zoom can be software/digital or exposed independently of pan/tilt;
        # do not disable its setting just because the camera is non-PTZ.
        try:
            self.zoom_checkbox.configure(state="normal")
        except self.ui.Error:
            pass
        self._set_manual_controls(bool(motorized))

    def _read_setting_var(self, var):
        """Read a GTK-backed setting value, accepting decimal commas."""
        try:
            return var.get()
        except self.ui.Error:
            if not isinstance(var, DoubleValue):
                raise

            return float(str(var.value).strip().replace(",", "."))

    def _preview_setting_changed(self):
        """Persist the settings-page preview checkbox immediately."""
        enabled=bool(self.vars["preview"].get())
        with self.shared["lock"]:
            self.shared["values"]["preview"]=enabled
            snapshot=dict(self.shared["values"])
        try:
            save_settings(snapshot)
        except OSError as exc:
            _log_print(f"Erreur sauvegarde de l’aperçu : {exc}", file=sys.stderr)
            return
        if not enabled:
            self.preview_window.withdraw()
        elif not self._tracking_is_active() and not (self.manual_thread and self.manual_thread.is_alive()):
            self._start_tracking()

    def apply_settings(self):
        """Apply every settings-page value to the live configuration and save it."""
        self._apply_settings(persist=True)

    def apply_settings_without_saving(self):
        """Apply every settings-page value live without writing the settings file."""
        self._apply_settings(persist=False)

    def _apply_settings(self, persist):
        with self.shared["lock"]:
            self.shared["values"].update(
                {key: self._read_setting_var(var) for key, var in self.vars.items()})
            self.shared["values"]["ai_mode"] = (
                "off" if self.shared["values"].get("ai_mode") == "off" else "auto")
            selected_backend = self._ai_backend_ids_by_label.get(
                self.ai_backend_var.get(), "auto")
            self.shared["values"]["ai_backend"] = selected_backend
            settings = dict(self.shared["values"])
        selected_mode = settings["ai_mode"]
        backend_changed = selected_backend != self.args.object_backend
        if persist:
            try:
                save_settings(settings)
                if settings.get("language", "en") != CURRENT_LANGUAGE:
                    self._show_message(tr("app_name"), tr("language_restart"))
            except OSError as exc:
                self._show_message(tr("app_name"), tr("save_error", error=exc), True)
                return

        if backend_changed:
            _log_print(f"Processeur IA demandé modifié : {_object_backend_label(selected_backend)}.")
        mode_changed = selected_mode != self.ai_mode
        self.ai_mode = selected_mode
        self.args.object_backend = selected_backend
        if mode_changed or (backend_changed and selected_mode == "auto"):
            self._ai_start_pending = selected_mode
            if self._tracking_is_active():
                self._stop_tracking()
            elif self.manual_thread is not None and self.manual_thread.is_alive():
                self._tracking_pending = True
                self._stop_manual(close_window=True)
            elif selected_mode == "auto":
                self._start_tracking()
            else:
                self.args.ai_mode = "off"
                self.args.objects = False
                self.args.track_object = None
                self._ai_start_pending = None
        if persist:
            _log_print(tr("settings_saved"))

    def show_settings(self, tab=0):
        self.root.deiconify(); self.root.lift()
        # Preserve the legacy tab=1 request for the manual PTZ controls.
        self.notebook.set_current_page(1 if tab == 1 else max(0, min(4, int(tab))))

    def hide_settings(self):
        self._manual_pending = False
        if self.manual_thread is not None and self.manual_thread.is_alive():
            self._stop_manual(close_window=False)
        self.root.withdraw()

    def _tracking_is_active(self):
        """Retourne l'état réel du suivi, d'après la vie du thread worker."""
        return self.worker is not None and self.worker.is_alive()

    def _current_tracking_args(self):
        return self._worker_args if self._worker_args is not None else self.args

    def _refresh_tracking_menu_if_needed(self):
        """Record tracking state; the isolated tray process owns its static menu."""
        self._last_tracking_state = self._tracking_is_active()

    def _toggle_tracking(self):
        """Bascule le suivi selon l'état effectif du thread de suivi."""
        if self._tracking_is_active():
            self._stop_tracking()
        else:
            self._start_tracking()

    def _start_tracking(self):
        if self._tracking_is_active():
            return
        if self.worker is not None and self.worker.is_alive():
            _log_print("[AVERTISSEMENT] Suivi non redémarré : ancien thread toujours actif.", file=sys.stderr)
            return
        if self._ai_start_pending is not None:
            mode = self._ai_start_pending
            self.args.ai_mode = mode
            self.args.objects = mode != "off"
            self.args.track_object = None
            self.args.object_hef = DEFAULT_OBJECT_MODEL
            self._ai_start_pending = None
        with self.shared["lock"]:
            selected_device = self.shared["values"].get("selected_device", "")
            self.args.object_backend = self.shared["values"].get("ai_backend", "auto")
        self.args.device = selected_device or self.args.device
        self._worker_args = argparse.Namespace(**vars(self.args))
        if self.manual_thread is not None and self.manual_thread.is_alive():
            self._tracking_pending = True
            self._stop_manual(close_window=True)
            return
        self.worker_stop = threading.Event()
        stop_event = self.worker_stop
        self.worker = threading.Thread(
            target=self._tracking_worker, args=(self._worker_args, stop_event),
            name="suivi-visage", daemon=True
        )
        self.worker.start()
        _log_print("Démarrage du suivi demandé.")

    def _tracking_worker(self, args, stop_event):
        try:
            run_tracking(args, self.shared, stop_event, self.tracking_commands)
        except Exception as exc:
            _log_print(f"Erreur du suivi : {exc}", file=sys.stderr)

    def _stop_tracking(self):
        if self.worker_stop is not None:
            self.worker_stop.set()
            _log_print("Arrêt du suivi demandé.")

    def _toggle_zoom(self):
        with self.shared["lock"]:
            self.shared["values"]["zoom_enabled"] = not self.shared["values"]["zoom_enabled"]
            enabled = self.shared["values"]["zoom_enabled"]
            snapshot = dict(self.shared["values"])
        save_settings(snapshot)
        _log_print(f"Zoom automatique {'activé' if enabled else 'désactivé'}.")

    def _hide_preview(self):
        """Masque la fenêtre d'aperçu sans la détruire."""
        self.preview_window.withdraw()
        with self.shared["lock"]:
            self.shared["values"]["preview"] = False
            snapshot=dict(self.shared["values"])
        if hasattr(self, "preview_checkbox") and self.preview_checkbox.w.get_active():
            self.preview_checkbox.w.set_active(False)
        elif hasattr(self, "vars") and "preview" in self.vars:
            self.vars["preview"].set(False)
        save_settings(snapshot)

    def _toggle_virtual_video(self):
        """Active/désactive le partage vers v4l2loopback."""
        with self.shared["lock"]:
            values = self.shared["values"]
            values["virtual_video"] = not values.get("virtual_video", False)
            enabled = values["virtual_video"]
            snapshot = dict(values)
        save_settings(snapshot)
        _log_print(f"VirtualVideo {'activée' if enabled else 'désactivée'}.")

    def _toggle_preview(self):
        """Active/désactive l'aperçu vidéo."""
        with self.shared["lock"]:
            self.shared["values"]["preview"] = not self.shared["values"]["preview"]
            enabled = self.shared["values"]["preview"]
            snapshot = dict(self.shared["values"])
        save_settings(snapshot)
        if hasattr(self, "preview_checkbox") and self.preview_checkbox.w.get_active() != enabled:
            self.preview_checkbox.w.set_active(enabled)
        elif hasattr(self, "vars") and "preview" in self.vars:
            self.vars["preview"].set(enabled)
        if not enabled:
            try:
                if self.preview_label.exists():
                    self.preview_window.withdraw()
            except self.ui.Error:
                pass
        elif not self._tracking_is_active() and not (self.manual_thread and self.manual_thread.is_alive()):
            self._start_tracking()
        _log_print(f"Aperçu vidéo {'activé' if enabled else 'désactivé'}.")

    def _rebuild_preview(self):
        self.preview_window=self.ui.Window(); self.preview_window.title(tr("preview_title")); self.preview_window.protocol("WM_DELETE_WINDOW",self._hide_preview)
        self.preview_window.w.set_default_size(800,500)
        box=self.ui.Box(); self.preview_window.w.set_child(box.w); self.preview_label=self.ui.preview(box); self.preview_label.pack()

    def _reset(self):
        self._reset_camera()

    def _show_manual(self):
        """Present the single settings window on its manual-controls tab."""
        self.show_settings(tab=1)

    def _reset_camera(self):
        """Queue the camera reset on its active owner thread, preserving capture."""
        if self._tracking_is_active():
            self.tracking_commands.put("reset")
            return
        if self.manual_thread is not None and self.manual_thread.is_alive():
            if self.manual_commands is not None:
                self.manual_commands.put(("reset", 0, 0))
            return
        with self.shared["lock"]:
            device = self.shared["values"].get("selected_device", "")
        def reset_idle_camera():
            try:
                reset_camera(device or self.args.device, wait=0.0)
            except Exception as exc:
                _log_print(f"Reset impossible : {exc}", file=sys.stderr)
        threading.Thread(target=reset_idle_camera, name="reset-camera", daemon=True).start()

    def _manual_setting_changed(self, key):
        """Persist a manual control option immediately when its checkbox changes."""
        if key not in self.manual_vars:
            return
        with self.shared["lock"]:
            self.shared["values"][key] = bool(self.manual_vars[key].get())
            snapshot = dict(self.shared["values"])
        try:
            save_settings(snapshot)
        except OSError as exc:
            _log_print(f"Erreur sauvegarde du réglage manuel {key} : {exc}", file=sys.stderr)

    def _manual_detect_once(self):
        """Queue exactly one IA inference on the latest manual-camera frame."""
        if (self.manual_commands is None or self.manual_thread is None
                or not self.manual_thread.is_alive()):
            return
        if self.manual_detect_button is not None:
            try:
                self.manual_detect_button.configure(state="disabled")
            except self.ui.Error:
                return
        self.manual_commands.put(("detect", 0, 0))

    def _manual_detection_worker(self, requests, results):
        """Run requested frames through the shared async Hailo pipeline."""
        async_detector = None
        try:
            while True:
                frame = requests.get()
                if frame is None:
                    break
                try:
                    if async_detector is None:
                        with self.shared["lock"]:
                            preferred_backend = self.shared["values"].get("ai_backend", "auto")
                        detector = create_object_detector(
                            self.args.object_hef, self.args.object_conf, preferred_backend
                        )
                        if detector is None:
                            results.put(("error", "aucun accélérateur Hailo/NVIDIA/Radeon/CPU disponible"))
                            continue
                        async_detector = AsyncObjectDetector(
                            detector, auto_upgrade_hailo=(preferred_backend == "auto"))
                    previous_version = async_detector.result_version()
                    async_detector.submit(frame)
                    while (async_detector.result_version() == previous_version
                           and not async_detector.closed.wait(0.02)):
                        pass
                    detections = async_detector.latest()
                    best = max(detections, key=lambda item: item["score"]) if detections else None
                    results.put(("result", best))
                except Exception as exc:
                    results.put(("error", str(exc)))
                    if async_detector is not None and async_detector.closed.is_set():
                        try:
                            async_detector.close()
                        except Exception:
                            pass
                        async_detector = None
        finally:
            if async_detector is not None:
                try:
                    async_detector.close()
                except Exception as exc:
                    _log_print(f"Erreur fermeture détecteur IA manuel : {exc}", file=sys.stderr)

    def _manual_press(self, pan, tilt, center=False):
        if self.manual_commands is not None:
            with self.shared["lock"]:
                values = self.shared["values"]
                invert_left_right = bool(values.get("manual_invert_left_right", False))
                invert_up_down = bool(values.get("manual_invert_up_down", False))
            pan, tilt = apply_manual_direction_inversion(
                pan, tilt, invert_left_right, invert_up_down)
            self.manual_commands.put(("center" if center else "move", pan, tilt))

    def _set_manual_controls(self, enabled):
        with self.shared["lock"]:
            motorized = self.shared["values"].get("camera_motorized")
        for button in self.manual_buttons:
            try:
                button.configure(state="normal" if enabled and motorized is not False else "disabled")
            except self.ui.Error:
                pass
        if self.manual_detect_button is not None:
            try:
                self.manual_detect_button.configure(
                    state="normal" if enabled else "disabled"
                )
            except self.ui.Error:
                pass

    def _close_manual(self):
        self._manual_pending = False
        self._stop_manual(close_window=True)

    def _stop_manual(self, close_window=False):
        if self.manual_stop is not None:
            self.manual_stop.set()
        if self.manual_commands is not None:
            self.manual_commands.put(("stop", 0, 0))
        # The controls now live in the persistent settings window; callers that
        # previously closed a standalone manual window must never destroy it.
        if close_window and self.notebook is not None:
            self.notebook.set_current_page(0)

    def _manual_worker(self):
        ptz = None
        cam = None
        detect_requests = queue.Queue()
        detect_results = queue.Queue()
        detect_thread = threading.Thread(
            target=self._manual_detection_worker,
            args=(detect_requests, detect_results),
            name="manual-one-shot-detection", daemon=True,
        )
        detect_thread.start()
        banner_status = None
        banner_message = None
        banner_last_activity = None
        detect_pending = False
        latest_frame = None
        try:
            with self.shared["lock"]:
                selected_device = self.shared["values"].get("selected_device", "")
            ptz = select_camera(selected_device or self.args.device)
            with self.shared["lock"]:
                values = self.shared["values"]
                selected_now = values.get("selected_device", "")
                if (not selected_now or
                        os.path.realpath(selected_now) == os.path.realpath(ptz.path)):
                    values["selected_device"] = ptz.path
                    values["camera_motorized"] = bool(ptz.motorized)
            # Le mode manuel arrêtait le worker de suivi (et donc sa capture)
            # avant d'ouvrir PTZ. Garder un FreshCamera dédié ici : le thread
            # GTK tray poll consumes PREVIEW_QUEUE on the main thread; the camera worker avoids UI access.
            # ce worker, tandis que le descripteur PTZ reste réservé aux commandes.
            cam = FreshCamera(ptz.path, self.args.width, self.args.height, self.args.fps)
            self.manual_status_queue.put(("ready", tr("camera_connected", mode=ptz.mode)))
            direction = (0, 0)
            last_move = 0.0
            interval = max(0.08, float(self.args.motor_interval))
            step = min(50.0, float(self.args.max_delta))
            last_seq = -1
            last_frame_at = time.monotonic()
            while not self.manual_stop.is_set():
                try:
                    command, pan, tilt = self.manual_commands.get(timeout=0.03)
                    if command == "stop":
                        direction = (0, 0)
                    elif command == "move":
                        direction = (pan, tilt)
                    elif command == "center":
                        direction = (0, 0)
                        if not ptz.center():
                            self.manual_status_queue.put(("message", tr("center_unavailable")))
                        else:
                            self.manual_status_queue.put(("message", tr("camera_centered")))
                    elif command == "reset":
                        direction = (0, 0)
                        reset_camera(ptz.path, wait=0.0)
                    elif command == "detect":
                        detect_pending = True
                except queue.Empty:
                    pass

                frame, seq = cam.latest(last_seq)
                if frame is not None:
                    last_seq = seq
                    last_frame_at = time.monotonic()
                    with self.shared["lock"]:
                        flip_manual_video = bool(
                            self.shared["values"].get("manual_invert_video", False))
                        rotate_manual_video_180 = bool(
                            self.shared["values"].get("manual_rotate_video_180", False))
                    # Appliquer les transformations avant l'aperçu et l'inférence :
                    # leurs coordonnées restent cohérentes avec l'image affichée.
                    manual_frame = apply_manual_video_transform(
                        frame, flip_manual_video, rotate_manual_video_180)
                    latest_frame = manual_frame
                    if detect_pending:
                        # L'inférence manuelle est indépendante du mode IA auto :
                        # seule cette frame fraîche est envoyée au worker lazy.
                        detect_requests.put(manual_frame.copy())
                        detect_pending = False
                elif time.monotonic() - last_frame_at > self.args.frame_timeout:
                    raise RuntimeError(
                        tr("no_new_frame")
                    )

                now = time.monotonic()
                while True:
                    try:
                        result_kind, result = detect_results.get_nowait()
                    except queue.Empty:
                        break
                    banner_last_activity = now
                    if result_kind == "error":
                        banner_status = None
                        banner_message = tr("detection_unavailable", error=result)
                    elif result is None:
                        banner_status = None
                        banner_message = tr("detection_none")
                    else:
                        banner_status = dict(result)
                        banner_message = None
                    # Le résultat est exclusivement affiché sur la preview.
                    # L'événement sert seulement à réactiver le bouton Détection.
                    self.manual_status_queue.put(("detection_done", None))
                if (banner_last_activity is not None
                        and now - banner_last_activity >= 5.0):
                    banner_status = None
                    banner_message = None
                    banner_last_activity = None
                with self.shared["lock"]:
                    preview_enabled = bool(self.shared["values"].get("preview", False))
                # Toujours rafraîchir la preview à partir du dernier frame caméra
                # conservé : le résultat de détection ne doit jamais devenir la
                # source vidéo ni laisser le bandeau recouvrir toute l'image.
                if preview_enabled and latest_frame is not None:
                    show_preview(
                        latest_frame, None, None, target_status=banner_status,
                        target_message=banner_message,
                    )
                if direction != (0, 0) and now - last_move >= interval:
                    with self.shared["lock"]:
                        invert_tilt = bool(self.shared["values"].get("invert_y", True))
                        invert_pan = bool(self.shared["values"].get("invert_pan", False))
                    try:
                        ptz.move(direction[0] * step, direction[1] * step,
                                 self.args.motor_interval, self.args.max_delta,
                                 invert_pan, invert_tilt)
                    except OSError as exc:
                        self.manual_status_queue.put(("error", tr("move_error", error=exc)))
                        break
                    last_move = now
        except Exception as exc:
            self.manual_status_queue.put(("error", tr("manual_error", error=exc)))
        finally:
            detect_requests.put(None)
            detect_thread.join(timeout=12.0)
            try:
                if cam is not None:
                    cam.close()
            finally:
                if ptz is not None:
                    ptz.close()
                self.manual_status_queue.put(("stopped", tr("manual_stopped")))

    def _advance_modes(self):
        manual_active = (
            self.manual_thread is not None and self.manual_thread.is_alive()
        )
        if self._camera_restart_tracking and not self._tracking_is_active():
            self._camera_restart_tracking = False
            self._start_tracking()
        if (self._camera_restart_manual and not manual_active
                and not self._tracking_is_active()):
            self._camera_restart_manual = False
            self._manual_pending = True
        if (self._manual_pending and not self._tracking_is_active()
                and not manual_active):
            self._manual_pending = False
            self.manual_stop = threading.Event()
            self.manual_commands = queue.Queue()
            self.manual_thread = threading.Thread(
                target=self._manual_worker, name="pilotage-manuel", daemon=True
            )
            self.manual_thread.start()
            manual_active = True
        if (self._ai_start_pending is not None and not self._tracking_is_active()
                and not manual_active):
            # Restart in the selected mode, including AI-off, which resumes
            # the original YuNet-only face tracking loop.
            self._start_tracking()
        if (self._tracking_pending and not self._tracking_is_active()
                and not manual_active):
            self._tracking_pending = False
            self._start_tracking()

    def _poll_manual_status(self):
        while True:
            try:
                kind, text = self.manual_status_queue.get_nowait()
            except queue.Empty:
                break
            if text is not None and self.manual_status is not None:
                try:
                    self.manual_status.configure(text=text or "")
                except self.ui.Error:
                    pass
            if kind == "detection_done":
                if self.manual_detect_button is not None:
                    try:
                        self.manual_detect_button.configure(
                            state="normal" if self.manual_thread and self.manual_thread.is_alive()
                            else "disabled"
                        )
                    except self.ui.Error:
                        pass
            if kind == "ready":
                self._set_manual_controls(True)
            elif kind in ("error", "stopped"):
                self._set_manual_controls(False)
            if kind == "error":
                _log_print(text, file=sys.stderr)

    def _icon_image(self):
        """Build a transparent RGBA tray icon with a recognizable camera."""
        image = self.Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = self.ImageDraw.Draw(image)
        blue = (37, 99, 235, 255)
        dark = (18, 45, 100, 255)
        white = (255, 255, 255, 255)
        # Lens sunshade/body, camera body and top viewfinder bump.
        draw.rounded_rectangle((5, 15, 59, 52), radius=8, fill=blue)
        draw.rounded_rectangle((15, 10, 29, 19), radius=3, fill=blue)
        draw.ellipse((19, 19, 45, 45), fill=dark, outline=white, width=3)
        draw.ellipse((25, 25, 39, 39), fill=blue, outline=white, width=2)
        draw.ellipse((48, 20, 53, 25), fill=(255, 210, 80, 255))
        return image.convert("RGBA")

    def _build_menu(self):
        """Return serializable menu rows for the isolated pystray worker."""
        with self.shared["lock"]:
            zoom_enabled = bool(self.shared["values"]["zoom_enabled"])
            preview_enabled = bool(self.shared["values"]["preview"])
            virtual_enabled = bool(self.shared["values"].get("virtual_video", False))
        zoom_text = tr("zoom_on") if zoom_enabled else tr("zoom_off")
        preview_text = tr("preview_on") if preview_enabled else tr("preview_off")
        if not self.preview_available:
            preview_text += " (indisponible)"
        virtual_text = tr("virtual_on") if virtual_enabled else tr("virtual_off")
        tracking_text = tr("stop_tracking") if self._tracking_is_active() else tr("start_tracking")
        return [
            {"label": tracking_text, "command": "toggle_tracking", "enabled": True},
            {"label": zoom_text, "command": "zoom", "enabled": True},
            {"label": preview_text, "command": "preview", "enabled": self.preview_available},
            {"label": virtual_text, "command": "virtual_video", "enabled": True},
            {"label": tr("reset_menu"), "command": "reset", "enabled": True},
            {"label": tr("settings_menu"), "command": "settings", "enabled": True},
            {"label": tr("quit"), "command": "quit", "enabled": True},
        ]

    def _run_icon(self):
        """Run pystray/AppIndicator in a separate GTK 3 process."""
        import base64
        import json
        import subprocess
        import sys
        try:
            png = self._icon_image()
            from io import BytesIO
            buffer = BytesIO()
            png.save(buffer, format="PNG")
            config = {"name": "follow_me", "title": tr("app_name"),
                      "icon_png": base64.b64encode(buffer.getvalue()).decode("ascii"),
                      "menu": self._build_menu()}
            env = os.environ.copy()
            env["PYSTRAY_BACKEND"] = "appindicator"
            self.tray_process = subprocess.Popen(
                [sys.executable, os.path.abspath(__file__), "--_follow-me-tray-worker"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                bufsize=1, env=env)
            self.tray_process.stdin.write(json.dumps(config, ensure_ascii=False) + "\n")
            self.tray_process.stdin.close()
            for line in self.tray_process.stdout:
                try:
                    message = json.loads(line)
                except (ValueError, TypeError):
                    continue
                GLib.idle_add(self._handle_tray_worker_message, message)
            return_code = self.tray_process.wait()
            if return_code and not self.closed.is_set():
                GLib.idle_add(self._handle_tray_worker_message,
                              {"error": f"Le processus tray s’est terminé (code {return_code})."})
        except Exception as exc:
            GLib.idle_add(self._handle_tray_worker_message, {"error": str(exc)})

    def _handle_tray_worker_message(self, message):
        """Marshal tray callbacks/errors from the child onto the GTK main loop."""
        if "action" in message:
            self.commands.put(message["action"])
        elif "error" in message and not self.closed.is_set():
            self.tray_failed = True
            _log_print(f"Erreur du tray : {message['error']}", file=sys.stderr)
            self.commands.put("tray_error")
        return GLib.SOURCE_REMOVE

    def _poll_commands(self):
        if getattr(self,"_closing",False): return GLib.SOURCE_REMOVE
        while True:
            try: command=self.commands.get_nowait()
            except queue.Empty: break
            if command=="toggle_tracking": self._toggle_tracking()
            elif command=="zoom": self._toggle_zoom()
            elif command=="preview": self._toggle_preview()
            elif command=="virtual_video": self._toggle_virtual_video()
            elif command=="reset": self._reset()
            elif command=="manual": self._show_manual()
            elif command=="settings": self.show_settings()
            elif command in ("tray_error","quit"): self.shutdown(); return GLib.SOURCE_REMOVE
        self._advance_modes(); self._poll_manual_status(); self._refresh_tracking_menu_if_needed()
        try: frame=PREVIEW_QUEUE.get_nowait()
        except queue.Empty: frame=None
        with self.shared["lock"]:
            preview_enabled=bool(self.shared["values"].get("preview",False)); motorized=self.shared["values"].get("camera_motorized"); selected=self.shared["values"].get("selected_device","")
        self._update_motorized_controls(motorized)
        if selected and selected in self.camera_combo.cget("values") and self.camera_var.get()!=selected: self.camera_var.set(selected)
        if frame is not None and preview_enabled:
            try:
                rgb=cv2.cvtColor(frame,cv2.COLOR_BGR2RGB) if cv2 is not None else frame[:,:,::-1].copy()
                rgb=np.ascontiguousarray(rgb); h,w=rgb.shape[:2]; data=GLib.Bytes.new(rgb.tobytes())
                self.preview_texture=Gdk.MemoryTexture.new(w,h,Gdk.MemoryFormat.R8G8B8,data,w*3)
                self.preview_label.w.set_paintable(self.preview_texture); self.preview_label.w.queue_draw()
                self.preview_label.w.set_size_request(max(320,w),max(180,h))
                if not self.preview_window.w.get_visible(): self.preview_window.deiconify()
            except Exception as exc: _log_print(f"Rendu GTK de l’aperçu impossible : {exc}",file=sys.stderr)
        elif not preview_enabled and self.preview_window.w.get_visible(): self.preview_window.withdraw()
        return GLib.SOURCE_CONTINUE if not self._closing else GLib.SOURCE_REMOVE

    def shutdown(self):
        if self.closed.is_set(): return
        self._set_lifecycle(LifecycleState.STOPPING)
        self.closed.set(); self._closing=True; self._stop_tracking(); self._manual_pending=False; self._stop_manual(close_window=True)
        if self.tray_process is not None and self.tray_process.poll() is None:
            try:
                self.tray_process.terminate()
            except OSError:
                pass
        self.gtk_app.quit()
    def run(self):
        self.icon_thread=threading.Thread(target=self._run_icon,name="tray-icon",daemon=True); self.icon_thread.start()
        with self.shared["lock"]: enabled=bool(self.shared["values"].get("preview",False))
        if enabled: self._start_tracking()
        self._after_id=GLib.timeout_add(50,self._poll_commands)
        self._set_lifecycle(LifecycleState.RUNNING)
        self.root.run_loop(); self._set_lifecycle(LifecycleState.STOPPING); self._stop_tracking()
        incomplete = False
        if self.worker is not None:
            self.worker.join(timeout=3)
            if self.worker.is_alive():
                incomplete = True
                _log_print("[AVERTISSEMENT] Arrêt incomplet : thread de suivi encore actif après 3 s.", file=sys.stderr)
        if self.manual_thread is not None:
            self.manual_thread.join(timeout=3)
            if self.manual_thread.is_alive():
                incomplete = True
                _log_print("[AVERTISSEMENT] Arrêt incomplet : thread manuel encore actif après 3 s.", file=sys.stderr)
        self.closed.set()
        if incomplete:
            self._set_lifecycle(LifecycleState.FAILED)
            return
        self._set_lifecycle(LifecycleState.STOPPED)
        if self.tray_failed:
            _log_print("Avertissement : tray indisponible ; poursuite du suivi en mode terminal.",file=sys.stderr)
            stop=threading.Event(); run_tracking(self.args,stop=stop)


def _run_gtk_preview(args, stop, tracking=False):
    """GTK4 preview: capture/tracking is threaded; all texture updates use GLib."""
    Gtk,Gdk=require_gtk4()
    from gi.repository import GLib,Gio
    app=Gtk.Application(application_id="org.mammouth.FollowMe.Preview",flags=Gio.ApplicationFlags.NON_UNIQUE)
    state={"camera":None,"seq":-1,"worker":None,"error":None,"texture":None}
    def activate(application):
        window=Gtk.ApplicationWindow(application=application); window.set_title(tr("preview_title")); window.set_default_size(800,500)
        picture=Gtk.Picture.new(); _set_picture_contain(picture); picture.set_size_request(640,360); picture.set_hexpand(True); picture.set_vexpand(True); window.set_child(picture)
        window.connect("close-request",lambda *_:(stop.set(),False)[1])
        key=Gtk.EventControllerKey.new(); key.connect("key-pressed",lambda _c,k,*a:(stop.set() or True) if k==Gdk.KEY_q else False); window.add_controller(key); window.present()
        if tracking:
            def work():
                try: run_tracking(args,stop=stop)
                except Exception as e: state["error"]=e; stop.set()
            state["worker"]=threading.Thread(target=work,name="tracking-worker",daemon=True); state["worker"].start()
        else:
            paths=[os.path.expanduser(args.device)] if args.device else sorted(glob.glob("/dev/v4l/by-id/*-video-index*") or glob.glob("/dev/video[0-9]*"))
            def capture():
                errors=[]
                for path in paths:
                    if stop.is_set(): return
                    cam=None
                    try:
                        cam=FreshCamera(path,args.width,args.height,args.fps); deadline=time.monotonic()+6
                        while not stop.is_set() and time.monotonic()<deadline:
                            frame,seq=cam.latest(-1)
                            if frame is not None: state["camera"]=cam; state["seq"]=seq; return
                            time.sleep(.05)
                        raise RuntimeError("aucune image reçue en 6 secondes")
                    except Exception as e:
                        errors.append(f"{path}: {e}")
                        if cam: cam.close()
                state["error"]=RuntimeError(" ; ".join(errors) or "aucun périphérique webcam trouvé"); stop.set()
            state["worker"]=threading.Thread(target=capture,name="camera-capture",daemon=True); state["worker"].start()
        def poll():
            frame=None
            if tracking:
                try: frame=PREVIEW_QUEUE.get_nowait()
                except queue.Empty: pass
            elif state["camera"] is not None:
                frame,seq=state["camera"].latest(state["seq"])
                if frame is not None: state["seq"]=seq
            if frame is not None:
                try:
                    rgb=cv2.cvtColor(frame,cv2.COLOR_BGR2RGB) if cv2 is not None else frame[:,:,::-1].copy(); rgb=np.ascontiguousarray(rgb); h,w=rgb.shape[:2]
                    state["texture"]=Gdk.MemoryTexture.new(w,h,Gdk.MemoryFormat.R8G8B8,GLib.Bytes.new(rgb.tobytes()),w*3)
                    picture.set_paintable(state["texture"]); picture.queue_draw(); picture.set_size_request(max(320,w),max(180,h))
                except Exception as e: state["error"]=e; stop.set()
            if state["error"] is not None: _log_print(f"Erreur aperçu GTK : {state['error']}",file=sys.stderr); stop.set()
            if stop.is_set():
                if state["camera"]: state["camera"].close(); state["camera"]=None
                application.quit(); return GLib.SOURCE_REMOVE
            return GLib.SOURCE_CONTINUE
        GLib.timeout_add(30,poll)
    app.connect("activate",activate); app.run([]); stop.set()
    if state["worker"]: state["worker"].join(timeout=7 if not tracking else 3)
    if state["camera"]: state["camera"].close()
    if tracking and state["error"]: raise state["error"]

def run_video_only_preview(args, stop=None):
    """Show camera video in native GTK4, without tracking or PTZ initialization."""
    stop=stop if stop is not None else threading.Event()
    _log_print("AI objets : désactivée (mode aperçu vidéo seul).")
    _log_print("Motorisation PTZ : non requise (mode aperçu vidéo seul).")
    return _run_gtk_preview(args,stop,False)

def run_console_preview(args, stop=None):
    """Show GTK4 preview while running tracking in a background thread."""
    return _run_gtk_preview(args,stop if stop is not None else threading.Event(),True)


def build_service_unit(args):
    """Construit le lancement systemd adapté à NixOS ou Debian."""
    extra = [arg for arg in sys.argv[1:]
             if arg not in ("--install-service", "--uninstall-service")]
    if is_nixos():
        inner = " ".join(shlex.quote(arg) for arg in [SERVICE_SCRIPT, *extra])
        nix_shell = require_command("nix-shell")
        exec_start = (
            f"{shlex.quote(nix_shell)} {shlex.quote(SERVICE_SHELL)} --run "
            f"{shlex.quote('python3 ' + inner)}"
        )
    else:
        # Debian/systemd : le même interpréteur de l'installation est utilisé,
        # sans présumer que python soit dans /usr/bin ni requérir nix-shell.
        python = sys.executable or shutil.which("python3")
        if not python:
            raise RuntimeError("Interpréteur Python 3 introuvable.")
        exec_start = " ".join(shlex.quote(arg) for arg in [python, SERVICE_SCRIPT, *extra])
    return f"""[Unit]
Description=Suivi de visage PTZ (follow_me)
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Type=simple
ExecStart={exec_start}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
"""


def install_service(args):
    """Copie le script et active une unité systemd utilisateur."""
    require_command("systemctl")
    if is_nixos():
        require_command("nix-shell")
    unit_dir = os.path.expanduser("~/.config/systemd/user")
    os.makedirs(SERVICE_DIR, mode=0o700, exist_ok=True)
    os.makedirs(unit_dir, exist_ok=True)

    shutil.copy2(os.path.abspath(__file__), SERVICE_SCRIPT)
    language_src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "camera_driver.lng")
    if os.path.isfile(language_src):
        shutil.copy2(language_src, os.path.join(SERVICE_DIR, "camera_driver.lng"))
    os.chmod(SERVICE_SCRIPT, 0o700)
    if is_nixos():
        with open(SERVICE_SHELL, "w", encoding="utf-8") as stream:
            stream.write(SHELL_NIX)
        os.chmod(SERVICE_SHELL, 0o600)

    unit_path = os.path.join(unit_dir, f"{SERVICE_NAME}.service")
    with open(unit_path, "w", encoding="utf-8") as stream:
        stream.write(build_service_unit(args))
    _log_print(f"Unité écrite : {unit_path}")
    _log_print(f"Script copié : {SERVICE_SCRIPT}")

    subprocess.run([require_command("systemctl"), "--user", "daemon-reload"], check=True)
    subprocess.run([require_command("systemctl"), "--user", "enable", "--now", SERVICE_NAME], check=True)
    _log_print(f"Service activé et démarré : systemctl --user status {SERVICE_NAME}")
    _log_print("Note : le service démarre avec la session graphique ; "
          "pour les réglages, lance le script normalement (tray) ou édite "
          "~/.config/follow_me/settings.json.")


def uninstall_service():
    """Arrête et supprime le service utilisateur."""
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        _log_print("systemctl introuvable dans PATH ; l'unité ne peut pas être arrêtée.",
              file=sys.stderr)
        return
    subprocess.run([systemctl, "--user", "disable", "--now", SERVICE_NAME],
                   check=False)
    unit_path = os.path.expanduser(f"~/.config/systemd/user/{SERVICE_NAME}.service")
    try:
        os.remove(unit_path)
    except FileNotFoundError:
        pass
    subprocess.run([systemctl, "--user", "daemon-reload"], check=False)
    subprocess.run([systemctl, "--user", "reset-failed"], check=False)
    _log_print("Service follow-me supprimé (les fichiers dans ~/.local/share/follow_me "
          "et les réglages sont conservés).")

_INSTANCE_LOCK_FD = None


def close_previous_instances():
    """Acquire an advisory single-instance lock; never signal other processes."""
    global _INSTANCE_LOCK_FD
    if _INSTANCE_LOCK_FD is not None:
        return True
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir and os.path.isdir(runtime_dir) and os.access(runtime_dir, os.W_OK):
        lock_dir = runtime_dir
    else:
        lock_dir = tempfile.gettempdir()
    lock_path = os.path.join(lock_dir, f"follow-me-{os.getuid()}.lock")
    try:
        open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_path, open_flags, 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            os.close(fd)
            _log_print("[AVERTISSEMENT] Fichier de verrou non sûr ; démarrage refusé.", file=sys.stderr)
            return False
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        _INSTANCE_LOCK_FD = fd  # Keep open for the full process lifetime.
        return True
    except BlockingIOError:
        try:
            os.close(fd)
        except (OSError, UnboundLocalError):
            pass
        try:
            with open(lock_path, encoding="ascii") as stream:
                owner = stream.read().strip() or "inconnu"
        except OSError:
            owner = "inconnu"
        _log_print(f"Une autre instance follow-me est déjà en cours (PID {owner}) ; démarrage annulé.", file=sys.stderr)
        return False
    except OSError as exc:
        try:
            os.close(fd)
        except (OSError, UnboundLocalError):
            pass
        _log_print(f"[AVERTISSEMENT] Verrouillage d’instance impossible ({exc}) ; démarrage refusé par sécurité.", file=sys.stderr)
        return False


def main():
    args = parse_args()
    if args.uninstall_service:
        uninstall_service()
        return
    if args.install_service:
        install_service(args)
        return
    # GTK is mandatory for normal execution; resolve the integrated Nix shell
    # first so its GTK 4 typelibs are visible, then pin Gtk/Gdk at 4.0.
    ensure_nix_environment(need_tray=not args.no_tray,
                           need_gui=bool(args.preview),
                           need_virtual_video=bool(args.virtual_video),
                           need_hailo=False)
    require_gtk4()
    # Run the recovery check at normal startup without changing the existing CLI.
    if not close_previous_instances():
        return
    hailo_usb_recovery()
    need_tray = not args.no_tray
    if need_tray:
        disable_tray, tray_detail = should_disable_gnome_tray()
        if disable_tray:
            _log_print(
                "Avertissement : GNOME n’expose aucun hôte StatusNotifier "
                f"({tray_detail}) ; démarrage sans tray. Le suivi continue en mode terminal.",
                file=sys.stderr)
            args.no_tray = True
            need_tray = False
    settings = load_settings(args) if need_tray else None
    global CURRENT_LANGUAGE
    if settings is not None:
        args.device = settings.get("selected_device") or args.device
        args.object_backend = settings.get("ai_backend", getattr(args, "object_backend", "auto"))
        CURRENT_LANGUAGE = settings.get("language", "en") if settings.get("language") in ("en", "fr") else "en"
        saved_ai_mode = settings.get("ai_mode", "off")
        saved_ai_mode = "off" if saved_ai_mode in ("off", "disabled", "none", False) else "auto"
        args.ai_mode = saved_ai_mode
        args.objects = saved_ai_mode != "off"
    if need_tray and settings["preview"]:
        args.preview = True
    if args.preview_only:
        global cv2
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            raise RuntimeError("--preview-only nécessite une session graphique (DISPLAY/WAYLAND_DISPLAY).")
        if cv2 is None:
            try:
                import cv2 as _cv2
                cv2 = _cv2
            except ImportError as exc:
                raise RuntimeError(f"OpenCV requis pour la capture webcam : {exc}") from exc
        require_gtk4()
        stop = threading.Event()
        def request_stop(_signum, _frame): stop.set()
        signal.signal(signal.SIGINT, request_stop)
        signal.signal(signal.SIGTERM, request_stop)
        run_video_only_preview(args, stop=stop)
        return
    check_startup_prerequisites(args, need_tray)
    if need_tray:
        try:
            if importlib.util.find_spec("pystray") is None:
                raise ImportError("module introuvable")
        except Exception as exc:
            _log_print(
                f"Avertissement : pystray indisponible ({exc}) ; "
                "poursuite sans icône de tray.", file=sys.stderr)
            args.no_tray = True
            need_tray = False
    if args.no_tray:
        if args.preview:
            try:
                require_gtk4()
            except RuntimeError as exc:
                _log_print("Avertissement : aperçu GTK 4 indisponible ; poursuite sans aperçu. " + str(exc),file=sys.stderr)
                args.preview=False
        stop = threading.Event()
        def request_stop(_signum, _frame): stop.set()
        signal.signal(signal.SIGINT, request_stop)
        signal.signal(signal.SIGTERM, request_stop)
        # Mode console historique : les options CLI gardent la priorité et la
        # boucle de suivi s'exécute dans le thread principal.
        if args.preview:
            run_console_preview(args, stop=stop)
        else:
            run_tracking(args, stop=stop)
        return
    try:
        app = TrayApplication(args, settings)
    except RuntimeError as exc:
        _log_print(f"Avertissement : {exc} Poursuite en mode terminal sans tray.",
              file=sys.stderr)
        args.no_tray = True
        args.preview = False
        stop = threading.Event()
        def request_stop(_signum, _frame): stop.set()
        signal.signal(signal.SIGINT, request_stop)
        signal.signal(signal.SIGTERM, request_stop)
        run_tracking(args, stop=stop)
        return
    try:
        app.run()
    except KeyboardInterrupt:
        app.shutdown()


def _run_tray_worker_process():
    """Private GTK 3/AppIndicator child process; protocol is JSON over stdio."""
    import base64
    import json
    import sys
    try:
        config = json.loads(sys.stdin.readline())
        from io import BytesIO
        import gi
        gi.require_version("Gtk", "3.0")
        from PIL import Image
        import pystray
        image = Image.open(BytesIO(base64.b64decode(config["icon_png"]))).convert("RGBA")
        def emit_action(command):
            print(json.dumps({"action": command}), flush=True)
        menu = pystray.Menu(*[
            pystray.MenuItem(
                row["label"],
                (lambda command: (lambda icon, item: emit_action(command)))(row["command"]),
                enabled=bool(row.get("enabled", True)))
            for row in config["menu"]
        ])
        icon = pystray.Icon(config["name"], image, config["title"], menu=menu)
        icon.run()
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), flush=True)
        return 1
    return 0


if __name__ == "__main__":
    if "--_follow-me-tray-worker" in sys.argv:
        sys.exit(_run_tray_worker_process())
    try:
        main()
    except (OSError, RuntimeError) as exc:
        _log_print(f"Erreur : {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        cv2_error = getattr(cv2, "error", None) if cv2 is not None else None
        if isinstance(cv2_error, type) and isinstance(exc, cv2_error):
            _log_print(f"Erreur : {exc}", file=sys.stderr)
            sys.exit(1)
        raise
