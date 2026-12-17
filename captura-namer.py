#!/usr/bin/env python3
"""Renomeia capturas de tela novas com data + descricao curta gerada por IA.

Roda como servico systemd de usuario. Vigia a pasta de capturas com inotify
(via ctypes, sem dependencia externa), chama o OpenCode com modelos gratuitos
de visao, renomeia o arquivo e mostra uma notificacao clicavel para ajuste
manual do nome. Guarda estado/historico em ~/.local/state/captura-namer.

Tambem tem comandos de manutencao:
  captura-namer status
  captura-namer pause [30m|2h|...]
  captura-namer resume
  captura-namer history [N]
  captura-namer undo [N]
  captura-namer scan [--dry-run] [--all-images] [--notify] [--force]
"""

import argparse
import contextlib
import ctypes
import ctypes.util
import datetime
import fcntl
import json
import os
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import tomllib
import uuid
from dataclasses import dataclass, field
from pathlib import Path

HOME = Path.home()
APP_NAME = "Captura Namer"
DEFAULT_CONFIG_PATH = Path(
    os.environ.get(
        "CAPTURA_NAMER_CONFIG",
        str(Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "captura-namer" / "config.toml"),
    )
).expanduser()

DEFAULT_MODELS = [
    "opencode/muse-ember-1.1-free",
    "opencode/nemotron-3.5-super-vl-free",
    "opencode/subq-savant-1.4-free",
    "opencode/hy4-flash-free",
    "opencode/mimo-v2.6-flash-free",
]
DEFAULT_PATTERN = r"^Captura de tela de \d{4}-\d{2}-\d{2} \d{2}-\d{2}-\d{2}.*\.(?:png|jpe?g|webp)$"
DEFAULT_PROMPT = (
    "Analise a imagem e responda APENAS com uma descricao curta em portugues "
    "(de 3 a 6 palavras) do conteudo da captura. Texto simples, sem pontuacao "
    "final, sem aspas e sem prefixos como 'Captura de tela'. "
    "Exemplo: Janela do terminal com erro de compilacao"
)
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
REFUSAL_RE = re.compile(
    r"^\s*(?:nao|não)\s+consigo\s+(?:visualizar|ver|analisar|processar)\s+"
    r"(?:a\s+)?(?:imagem|imagens)\b"
    r"|(?:nao|não)\s+suporta\s+(?:entrada\s+de\s+)?imagens?\b"
    r"|modelo\s+(?:nao|não)\s+suporta\b"
    r"|^\s*erro\s*:\s*este\s+modelo\b",
    re.IGNORECASE,
)

NOTIFY_ACTION_RENAME = "default"
NOTIFY_ACTION_OPEN = "open"
NOTIFY_ACTION_UNDO = "undo"


def _env_path(name, default):
    value = os.environ.get(name)
    return Path(value).expanduser() if value else default


def _which(env_name, *candidates):
    value = os.environ.get(env_name)
    if value:
        return value
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    for name in candidates:
        if name and "/" not in name:
            found = shutil.which(name)
            if found:
                return found
    return candidates[0] if candidates else ""


OPENCODE_BIN = _which("CAPTURA_NAMER_OPENCODE", str(HOME / ".opencode" / "bin" / "opencode"), "opencode")
NOTIFY_BIN = _which("CAPTURA_NAMER_NOTIFY", "/usr/bin/notify-send", "notify-send")
ZENITY_BIN = _which("CAPTURA_NAMER_ZENITY", "/usr/bin/zenity", "zenity")
MAGICK_BIN = _which("CAPTURA_NAMER_MAGICK", "/usr/bin/magick", "magick")
STAT_BIN = _which("CAPTURA_NAMER_STAT", "/usr/bin/stat", "stat")
OPEN_BIN = _which("CAPTURA_NAMER_OPEN", "/usr/bin/xdg-open", "xdg-open", "/usr/bin/gio", "gio")
DIALOG_SCRIPT = Path(__file__).with_name("rename_dialog.py")


@dataclass
class Config:
    watch_dir: Path
    state_dir: Path
    models: list[str]
    model_timeout: int = 25
    total_model_budget: int = 70
    name_template: str = "{date} - {desc}"
    only_screenshot_names: bool = True
    screenshot_pattern: str = DEFAULT_PATTERN
    notify: bool = True
    notify_on_failure: bool = True
    dialog_backend: str = "auto"
    screenshot_re: re.Pattern = field(init=False, repr=False)

    def __post_init__(self):
        self.screenshot_re = re.compile(self.screenshot_pattern)


CFG: Config
CONFIG_MTIME = None
RELOAD_REQUESTED = False
seen = {}
state_lock = threading.RLock()
dialog_lock = threading.Lock()


def log(msg):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def _config_mtime():
    try:
        return DEFAULT_CONFIG_PATH.stat().st_mtime_ns
    except FileNotFoundError:
        return None
    except OSError:
        return None


def _default_config():
    return Config(
        watch_dir=_env_path("CAPTURA_NAMER_WATCH_DIR", HOME / "Imagens" / "Capturas de tela"),
        state_dir=_env_path("CAPTURA_NAMER_STATE_DIR", HOME / ".local" / "state" / "captura-namer"),
        models=[m.strip() for m in os.environ.get("CAPTURA_NAMER_MODELS", ",".join(DEFAULT_MODELS)).split(",") if m.strip()],
    )


def _apply_file(cfg, data):
    if not isinstance(data, dict):
        raise ValueError("o arquivo de configuracao nao contem uma tabela TOML")
    path_keys = {"watch_dir": "watch_dir", "state_dir": "state_dir"}
    for key, attr in path_keys.items():
        if key in data:
            value = data[key]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{key} deve ser um caminho de texto")
            setattr(cfg, attr, Path(value).expanduser())
    if "models" in data:
        models = data["models"]
        if not isinstance(models, list) or not models or not all(isinstance(m, str) and m.strip() for m in models):
            raise ValueError("models deve ser uma lista nao vazia de textos")
        cfg.models = [m.strip() for m in models]
    int_keys = {"model_timeout": "model_timeout", "total_model_budget": "total_model_budget"}
    for key, attr in int_keys.items():
        if key in data:
            value = data[key]
            if not isinstance(value, int) or value <= 0:
                raise ValueError(f"{key} deve ser um inteiro positivo")
            setattr(cfg, attr, value)
    str_keys = {
        "name_template": "name_template",
        "screenshot_pattern": "screenshot_pattern",
        "dialog_backend": "dialog_backend",
    }
    for key, attr in str_keys.items():
        if key in data:
            value = data[key]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{key} deve ser um texto nao vazio")
            setattr(cfg, attr, value)
    bool_keys = {
        "only_screenshot_names": "only_screenshot_names",
        "notify": "notify",
        "notify_on_failure": "notify_on_failure",
    }
    for key, attr in bool_keys.items():
        if key in data:
            value = data[key]
            if not isinstance(value, bool):
                raise ValueError(f"{key} deve ser true ou false")
            setattr(cfg, attr, value)


def _apply_env(cfg):
    cfg.watch_dir = _env_path("CAPTURA_NAMER_WATCH_DIR", cfg.watch_dir)
    cfg.state_dir = _env_path("CAPTURA_NAMER_STATE_DIR", cfg.state_dir)
    models = os.environ.get("CAPTURA_NAMER_MODELS")
    if models:
        cfg.models = [m.strip() for m in models.split(",") if m.strip()]
    if os.environ.get("CAPTURA_NAMER_DIALOG"):
        cfg.dialog_backend = "env"
    return cfg


def load_config(previous=None):
    cfg = previous or _default_config()
    cfg = Config(
        watch_dir=cfg.watch_dir,
        state_dir=cfg.state_dir,
        models=list(cfg.models),
        model_timeout=cfg.model_timeout,
        total_model_budget=cfg.total_model_budget,
        name_template=cfg.name_template,
        only_screenshot_names=cfg.only_screenshot_names,
        screenshot_pattern=cfg.screenshot_pattern,
        notify=cfg.notify,
        notify_on_failure=cfg.notify_on_failure,
        dialog_backend=cfg.dialog_backend,
    )
    if DEFAULT_CONFIG_PATH.is_file():
        try:
            with open(DEFAULT_CONFIG_PATH, "rb") as fh:
                _apply_file(cfg, tomllib.load(fh))
        except Exception as exc:
            log(f"aviso: configuracao invalida em {DEFAULT_CONFIG_PATH}: {exc}")
            if previous is not None:
                return previous
            cfg = _default_config()
    cfg = _apply_env(cfg)
    if not cfg.models:
        log("aviso: lista de modelos vazia; usando os modelos padrao")
        cfg.models = list(DEFAULT_MODELS)
    try:
        re.compile(cfg.screenshot_pattern)
    except re.error as exc:
        log(f"aviso: screenshot_pattern invalido ({exc}); usando o padrao")
        cfg.screenshot_pattern = DEFAULT_PATTERN
    try:
        cfg.__post_init__()
    except re.error:
        cfg.screenshot_pattern = DEFAULT_PATTERN
        cfg.__post_init__()
    if cfg.dialog_backend not in ("auto", "gtk", "zenity", "env"):
        log(f"aviso: dialog_backend desconhecido ({cfg.dialog_backend}); usando auto")
        cfg.dialog_backend = "auto"
    return cfg


def maybe_reload_config(force=False):
    global CFG, CONFIG_MTIME
    mtime = _config_mtime()
    if not force and mtime == CONFIG_MTIME:
        return False
    new = load_config(previous=CFG)
    if new.state_dir != CFG.state_dir:
        log("config: state_dir mudou; mantendo o antigo ate reiniciar o servico")
        new.state_dir = CFG.state_dir
    CFG = new
    CONFIG_MTIME = mtime
    if force:
        log(f"configuracao carregada: {DEFAULT_CONFIG_PATH}")
    else:
        log("configuracao recarregada")
    return True


def ensure_state_dir():
    CFG.state_dir.mkdir(parents=True, exist_ok=True)


def state_path(name):
    return CFG.state_dir / name


def load_seen():
    seen.clear()
    path = state_path("seen.tsv")
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                parts = line.rstrip("\n").split("\t", 1)
                if len(parts) == 2 and parts[0] and parts[1]:
                    seen[parts[0]] = parts[1]
    except FileNotFoundError:
        pass
    except Exception as exc:
        log(f"aviso: nao foi possivel ler {path}: {exc!r}")


def save_seen():
    path = state_path("seen.tsv")
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        for key, name in seen.items():
            fh.write(f"{key}\t{name}\n")
    os.replace(tmp, path)


def set_seen(key, name):
    """Chamar com o lock de estado adquirido."""
    seen[key] = name
    try:
        save_seen()
    except Exception as exc:
        log(f"aviso: falha ao salvar estado: {exc!r}")


def forget_seen(key):
    """Remove a marca de processado (usado quando a IA falha, para o scan pegar)."""
    with state_guard(reload=True):
        if seen.pop(key, None) is not None:
            try:
                save_seen()
            except Exception as exc:
                log(f"aviso: falha ao salvar estado: {exc!r}")


@contextlib.contextmanager
def state_guard(reload=False):
    with state_lock:
        ensure_state_dir()
        lock_path = state_path("state.lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            if reload:
                load_seen()
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def file_key(path):
    st = path.stat()
    btime = 0
    try:
        proc = subprocess.run(
            [STAT_BIN, "-c", "%W", str(path)],
            capture_output=True, text=True, timeout=3,
        )
        if proc.returncode == 0:
            btime = int(proc.stdout.strip() or 0)
    except Exception:
        btime = 0
    return f"{st.st_ino}:{btime}" if btime > 0 else str(st.st_ino)


def read_history():
    path = state_path("history.jsonl")
    entries = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(entry, dict):
                    entries.append(entry)
    except FileNotFoundError:
        pass
    except Exception as exc:
        log(f"aviso: nao foi possivel ler {path}: {exc!r}")
    for index, entry in enumerate(entries):
        entry.setdefault("id", f"legacy-{index + 1}")
    return entries


def append_history(entry):
    path = state_path("history.jsonl")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as exc:
        log(f"aviso: falha ao gravar historico: {exc!r}")


def history_undone_ids(entries):
    return {entry.get("undoes") for entry in entries if entry.get("source") == "undo"}


def read_control():
    try:
        with open(state_path("control.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        log(f"aviso: control.json invalido: {exc!r}")
        return {}


def write_control(data):
    path = state_path("control.json")
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, path)


def pause_info():
    ctrl = read_control()
    if not ctrl.get("paused"):
        return False, None
    until = ctrl.get("until")
    if isinstance(until, (int, float)) and until <= time.time():
        return False, None
    return True, until


def expire_pause_if_needed():
    with state_guard():
        ctrl = read_control()
        until = ctrl.get("until")
        if ctrl.get("paused") and isinstance(until, (int, float)) and until <= time.time():
            write_control({"paused": False, "until": None})
            log("pausa expirou; voltando a analisar capturas")


def format_pause_until(until):
    if until is None:
        return "indefinidamente"
    return datetime.datetime.fromtimestamp(until).strftime("%d/%m/%Y %H:%M")


def parse_duration(value):
    match = re.fullmatch(r"(\d+)([smhd])", value.strip().lower())
    if not match:
        raise ValueError("duracao invalida; use por exemplo 30m, 2h ou 1d")
    amount = int(match.group(1))
    unit = match.group(2)
    factor = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    if amount <= 0:
        raise ValueError("a duracao precisa ser maior que zero")
    return amount * factor


# ---------------------------------------------------------------- imagem

def wait_until_ready(path, timeout=8.0):
    deadline = time.monotonic() + timeout
    last_sig = None
    stable_since = time.monotonic()
    fails = 0
    while time.monotonic() < deadline:
        try:
            st = path.stat()
        except FileNotFoundError:
            return False
        sig = (st.st_size, st.st_mtime_ns)
        if sig != last_sig:
            last_sig = sig
            stable_since = time.monotonic()
        elif time.monotonic() - stable_since >= 0.25 and st.st_size > 0:
            try:
                proc = subprocess.run(
                    [MAGICK_BIN, "identify", "-ping", str(path)],
                    capture_output=True, timeout=5,
                )
            except Exception:
                proc = None
            if proc is not None and proc.returncode == 0:
                return True
            fails += 1
            if fails >= 4:
                return False
            stable_since = time.monotonic()
        time.sleep(0.1)
    return False


def is_image(path):
    return path.suffix.lower() in IMAGE_EXTS


def filter_ok(path):
    if not CFG.only_screenshot_names:
        return True
    return bool(CFG.screenshot_re.match(path.name))


def looks_already_named(path):
    return bool(re.match(r"^\d{4}-\d{2}-\d{2} - ", path.name))


def parse_opencode_output(stdout):
    texts = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "text":
            part = ev.get("part") or {}
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                texts.append(text)
        elif ev.get("type") == "error":
            return None
    text = " ".join(" ".join(texts).split())
    return text or None


def clean_description(raw):
    if not raw:
        return None
    line = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")
    line = re.sub(r"^\\(?:textbf|textit|text|mathrm)\{(.*)\}$", r"\1", line)
    for _ in range(4):
        cleaned = line.strip(" \t*_\"'\u201c\u201d\u2018\u2019\x60.,;:!?\u2026\u2013\u2014-")
        if cleaned == line:
            break
        line = cleaned
    line = re.sub(r"^(?:[\u2022>#]+|\d+[.)])\s*", "", line)
    line = re.sub(r"[\x00-\x1f\x7f]", " ", line)
    for ch in '/\\*?"<>|:':
        line = line.replace(ch, " ")
    line = re.sub(r"\s+", " ", line).strip()
    line = line.strip(" .,;:!?\u2026-\u2013\u2014")
    if not line:
        return None
    if REFUSAL_RE.search(line):
        return None
    words = line.split()
    if len(words) < 2 or len(words) > 8:
        return None
    if len(line) > 70:
        line = " ".join(line[:70].rsplit(" ", 1)[0].split()).strip(" .,;:!?\u2026-\u2013\u2014")
    return line or None


def sanitize_stem(raw):
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    text = text.splitlines()[0]
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    text = text.replace("/", "-")
    text = re.sub(r"\s+", " ", text).strip()
    text = text.strip(" .")
    if not text:
        return None
    return text[:180].rstrip(" .")


def sanitize_manual_name(raw, ext):
    if not raw:
        return None
    name = raw.strip().splitlines()[0].strip()
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    name = name.replace("/", "-")
    name = name.strip()
    if not name:
        return None
    low = name.lower()
    if low.endswith(ext.lower()):
        name = name[: -len(ext)] + ext
    else:
        other = re.search(r"\.(?:png|jpe?g|webp|bmp|tiff?)$", name, re.IGNORECASE)
        if other:
            name = name[: other.start()]
        name += ext
    base = sanitize_stem(name[: -len(ext)])
    if not base:
        return None
    name = base + ext
    if len(name) > 200:
        name = name[: 200 - len(ext)].rstrip() + ext
    return name


def capture_date(path):
    match = re.search(r"(\d{4})-(\d{2})-(\d{2})", path.name)
    if match:
        try:
            datetime.date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            return match.group(0)
        except ValueError:
            pass
    return datetime.datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")


def name_stem(date, description):
    template = CFG.name_template or "{date} - {desc}"
    text = template.replace("{date}", date).replace("{desc}", description)
    return sanitize_stem(text)


def unique_target(stem, ext, exclude=None):
    candidate = CFG.watch_dir / f"{stem}{ext}"
    n = 2
    while candidate != exclude and candidate.exists():
        candidate = CFG.watch_dir / f"{stem} ({n}){ext}"
        n += 1
    return candidate


def ask_model(image):
    start = time.monotonic()
    for model in CFG.models:
        remaining = CFG.total_model_budget - (time.monotonic() - start)
        if remaining <= 3:
            break
        cmd = [
            OPENCODE_BIN, "run", "--archived", "--format", "json",
            "-m", model, "-f", str(image), DEFAULT_PROMPT,
        ]
        try:
            proc = subprocess.run(
                cmd, cwd=str(CFG.state_dir), capture_output=True, text=True,
                timeout=min(CFG.model_timeout, remaining),
            )
        except subprocess.TimeoutExpired:
            log(f"modelo {model}: timeout")
            continue
        except OSError as exc:
            log(f"falha ao executar opencode ({OPENCODE_BIN}): {exc!r}")
            break
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip().replace("\n", " ")[:200]
            log(f"modelo {model}: saiu com codigo {proc.returncode}: {err}")
            continue
        raw = parse_opencode_output(proc.stdout)
        if not raw:
            log(f"modelo {model}: resposta vazia/invalida")
            continue
        desc = clean_description(raw)
        if not desc:
            log(f"modelo {model}: resposta rejeitada: {raw[:120]!r}")
            continue
        return desc, model
    return None, None


# ---------------------------------------------------------------- acoes

def notify_async(title, body, icon=None):
    if not CFG.notify:
        return
    cmd = [NOTIFY_BIN, f"--app-name={APP_NAME}"]
    if icon:
        cmd.append(f"--icon={icon}")
    cmd += [title, body]
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        log(f"falha ao notificar: {exc!r}")


def open_path(path):
    try:
        if os.path.basename(OPEN_BIN) == "gio":
            cmd = [OPEN_BIN, "open", str(path)]
        else:
            cmd = [OPEN_BIN, str(path)]
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        log(f"falha ao abrir {path.name}: {exc!r}")


def notification_worker(kind, path, entry_id=None):
    if kind == "auto":
        title = "Captura renomeada"
        actions = [
            f"{NOTIFY_ACTION_RENAME}=Renomear",
            f"{NOTIFY_ACTION_OPEN}=Abrir",
            f"{NOTIFY_ACTION_UNDO}=Desfazer",
        ]
    elif kind == "failure":
        title = "Não consegui descrever a captura"
        actions = [
            f"{NOTIFY_ACTION_RENAME}=Tentar novamente",
            f"{NOTIFY_ACTION_OPEN}=Abrir",
        ]
    else:
        title = "Nome atualizado"
        actions = [
            f"{NOTIFY_ACTION_OPEN}=Abrir",
            f"{NOTIFY_ACTION_UNDO}=Desfazer",
        ]
    cmd = [NOTIFY_BIN, f"--app-name={APP_NAME}", f"--icon={path}"]
    for action in actions:
        cmd += ["-A", action]
    cmd += ["-w", title, path.name]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except OSError as exc:
        log(f"falha ao mostrar notificacao: {exc!r}")
        return
    action = (proc.stdout or "").strip().splitlines()
    action = action[-1].strip() if action else ""
    if not action:
        return
    if kind == "auto":
        if action == NOTIFY_ACTION_RENAME:
            prompt_rename(path)
        elif action == NOTIFY_ACTION_OPEN:
            open_path(path)
        elif action == NOTIFY_ACTION_UNDO:
            undo_entry_by_id(entry_id)
    elif kind == "failure":
        if action == NOTIFY_ACTION_RENAME:
            retry_file(path)
        elif action == NOTIFY_ACTION_OPEN:
            open_path(path)
    elif kind == "confirm":
        if action == NOTIFY_ACTION_OPEN:
            open_path(path)
        elif action == NOTIFY_ACTION_UNDO:
            undo_entry_by_id(entry_id)


def start_notification(kind, path, entry_id=None):
    if not CFG.notify:
        return
    thread = threading.Thread(
        target=notification_worker, args=(kind, path, entry_id), daemon=True,
        name=f"notify-{kind}-{path.stem}",
    )
    thread.start()


def run_zenity(path):
    try:
        proc = subprocess.run(
            [
                ZENITY_BIN, "--entry", "--title=Renomear captura",
                "--text=Novo nome da captura:", f"--entry-text={path.name}",
                "--width=560",
            ],
            capture_output=True, text=True,
        )
    except OSError as exc:
        log(f"falha ao abrir janela zenity: {exc!r}")
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def run_dialog(path):
    backend = CFG.dialog_backend
    if backend == "env" or os.environ.get("CAPTURA_NAMER_DIALOG"):
        dialog = os.environ.get("CAPTURA_NAMER_DIALOG")
        if not dialog:
            return run_zenity(path)
        try:
            proc = subprocess.run([dialog, str(path), path.name], capture_output=True, text=True)
        except OSError as exc:
            log(f"falha ao abrir dialogo configurado: {exc!r}")
            return None
        if proc.returncode == 0:
            return proc.stdout.strip() or None
        return None
    if backend in ("auto", "gtk") and DIALOG_SCRIPT.is_file():
        try:
            proc = subprocess.run(
                [sys.executable, str(DIALOG_SCRIPT), str(path), path.name],
                capture_output=True, text=True,
            )
        except OSError as exc:
            log(f"falha ao abrir dialogo GTK: {exc!r}")
            proc = None
        if proc is not None:
            if proc.returncode == 0:
                return proc.stdout.strip() or None
            if proc.returncode == 1:
                return None
            log(f"dialogo GTK indisponivel (codigo {proc.returncode}); usando zenity")
    return run_zenity(path)


def prompt_rename(path):
    with dialog_lock:
        if not path.exists():
            log(f"ignorando clique: arquivo nao existe mais: {path.name}")
            return
        raw = run_dialog(path)
        if not raw:
            return
        ext = path.suffix
        new_name = sanitize_manual_name(raw, ext)
        if not new_name:
            log("nome invalido informado na janela; nada alterado")
            return
        stem = new_name[: -len(ext)]
        entry_id = uuid.uuid4().hex[:12]
        with state_guard(reload=True):
            if not path.exists():
                log(f"arquivo sumiu antes de renomear: {path.name}")
                return
            target = unique_target(stem, ext, exclude=path)
            if target == path:
                return
            try:
                key = file_key(path)
                os.rename(path, target)
            except OSError as exc:
                log(f"falha ao renomear manualmente {path.name}: {exc!r}")
                return
            set_seen(key, target.name)
            append_history({
                "id": entry_id,
                "time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                "old": path.name,
                "new": target.name,
                "source": "manual",
            })
        log(f"renomeado manualmente: {path.name} -> {target.name}")
        start_notification("confirm", target, entry_id)


def retry_file(path):
    paused, until = pause_info()
    if paused:
        notify_async("Captura Namer pausado", f"Retome para tentar novamente ({format_pause_until(until)}).")
        return
    if not path.exists():
        notify_async("Arquivo nao encontrado", path.name)
        return
    process_new_file(path, notify=True, force=True, ignore_filter=True)


def undo_target_locked(target):
    """Desfaz uma entrada. Chamar com state_guard(reload=True)."""
    current = CFG.watch_dir / target.get("new", "")
    old_name = target.get("old", "")
    if not old_name:
        return False, "entrada sem nome antigo"
    if not current.exists():
        return False, f"arquivo atual nao existe: {current.name}"
    old_path = CFG.watch_dir / old_name
    ext = old_path.suffix
    target_path = unique_target(old_path.stem, ext, exclude=current)
    try:
        key = file_key(current)
        os.rename(current, target_path)
    except OSError as exc:
        return False, f"falha ao renomear: {exc}"
    set_seen(key, target_path.name)
    append_history({
        "id": uuid.uuid4().hex[:12],
        "time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "old": current.name,
        "new": target_path.name,
        "source": "undo",
        "undoes": target.get("id"),
    })
    log(f"desfeito: {current.name} -> {target_path.name}")
    return True, target_path.name


def undo_entry_by_id(entry_id):
    if not entry_id:
        return False, "entrada invalida"
    with state_guard(reload=True):
        entries = read_history()
        undone = history_undone_ids(entries)
        target = next((e for e in entries if e.get("id") == entry_id), None)
        if target is None or target.get("source") not in ("auto", "manual") or target.get("id") in undone:
            return False, "este rename nao pode mais ser desfeito"
        ok, message = undo_target_locked(target)
    if ok:
        notify_async("Nome restaurado", message)
    else:
        log(f"nao foi possivel desfazer: {message}")
        notify_async("Não foi possível desfazer", message)
    return ok, message


# ---------------------------------------------------------------- processamento

def process_new_file(path, notify=True, force=False, ignore_filter=False):
    path = Path(path)
    if path.name.startswith(".") or not is_image(path):
        return None
    if not ignore_filter and not filter_ok(path):
        return None
    if not path.is_file():
        return None
    paused, until = pause_info()
    if paused:
        log(f"pausado; ignorando {path.name}")
        return None
    try:
        key = file_key(path)
    except FileNotFoundError:
        return None
    if not force:
        with state_guard(reload=True):
            known = seen.get(key)
            if known == path.name:
                return None
            if known is not None and (CFG.watch_dir / known).exists():
                log(f"ignorando {path.name}: mesmo inode de {known}")
                return None
    if not wait_until_ready(path):
        log(f"arquivo nao ficou pronto (invalido ou incompleto): {path.name}")
        return None
    try:
        key = file_key(path)
    except FileNotFoundError:
        return None
    with state_guard(reload=True):
        if not force:
            known = seen.get(key)
            if known == path.name:
                return None
        set_seen(key, path.name)
    desc, model = ask_model(path)
    if not desc:
        log(f"nenhum modelo descreveu {path.name}; mantendo nome original")
        forget_seen(key)
        if notify and CFG.notify_on_failure:
            start_notification("failure", path)
        return None
    date = capture_date(path)
    stem = name_stem(date, desc)
    if not stem:
        log(f"nome gerado invalido para {path.name}; mantendo original")
        forget_seen(key)
        if notify and CFG.notify_on_failure:
            start_notification("failure", path)
        return None
    ext = path.suffix
    entry_id = uuid.uuid4().hex[:12]
    target = None
    with state_guard(reload=True):
        if not path.exists():
            return None
        target = unique_target(stem, ext, exclude=path)
        if target == path:
            return None
        try:
            os.rename(path, target)
        except OSError as exc:
            log(f"falha ao renomear {path.name}: {exc!r}")
            return None
        set_seen(key, target.name)
        append_history({
            "id": entry_id,
            "time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "old": path.name,
            "new": target.name,
            "source": "auto",
            "model": model,
        })
    log(f"renomeado: {path.name} -> {target.name} (modelo {model})")
    if notify:
        start_notification("auto", target, entry_id)
    return target


# ---------------------------------------------------------------- inotify

IN_CLOSE_WRITE = 0x00000008
IN_MOVED_TO = 0x00000080
IN_ISDIR = 0x40000000
IN_IGNORED = 0x00008000
IN_ONLYDIR = 0x01000000


def _handle_hup(_signum, _frame):
    global RELOAD_REQUESTED
    RELOAD_REQUESTED = True


def watch_loop():
    libc_path = ctypes.util.find_library("c") or "libc.so.6"
    libc = ctypes.CDLL(libc_path, use_errno=True)
    libc.inotify_init1.argtypes = [ctypes.c_int]
    libc.inotify_init1.restype = ctypes.c_int
    libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    libc.inotify_add_watch.restype = ctypes.c_int

    global RELOAD_REQUESTED
    fd = None
    current_dir = None
    try:
        while True:
            if RELOAD_REQUESTED:
                RELOAD_REQUESTED = False
                maybe_reload_config(force=True)
            else:
                maybe_reload_config()
            if current_dir is not None and CFG.watch_dir != current_dir:
                log("pasta de capturas mudou; recriando vigia")
                if fd is not None:
                    os.close(fd)
                fd = None
                current_dir = None
            if fd is None:
                if not CFG.watch_dir.is_dir():
                    log(f"pasta nao encontrada: {CFG.watch_dir}; aguardando...")
                    time.sleep(2)
                    continue
                fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
                if fd < 0:
                    err = ctypes.get_errno()
                    raise OSError(err, os.strerror(err))
                wd = libc.inotify_add_watch(
                    fd, os.fsencode(str(CFG.watch_dir)),
                    IN_CLOSE_WRITE | IN_MOVED_TO | IN_ONLYDIR,
                )
                if wd < 0:
                    err = ctypes.get_errno()
                    os.close(fd)
                    fd = None
                    log(f"falha ao vigiar {CFG.watch_dir}: {os.strerror(err)}; tentando de novo em 2s")
                    time.sleep(2)
                    continue
                current_dir = CFG.watch_dir
                log(f"vigilando: {current_dir}")
            readable, _, _ = select.select([fd], [], [], 1.0)
            expire_pause_if_needed()
            if not readable:
                continue
            try:
                data = os.read(fd, 65536)
            except BlockingIOError:
                continue
            if not data:
                continue
            offset = 0
            ignored = False
            events = []
            while offset + 16 <= len(data):
                _wd, mask, _cookie, length = struct.unpack_from("<iIII", data, offset)
                offset += 16
                name_bytes = data[offset:offset + length]
                offset += length
                if mask & IN_IGNORED:
                    ignored = True
                    continue
                if mask & IN_ISDIR:
                    continue
                if not (mask & (IN_CLOSE_WRITE | IN_MOVED_TO)):
                    continue
                if length == 0:
                    continue
                name = os.fsdecode(name_bytes.split(b"\0", 1)[0])
                if name:
                    events.append(name)
            for name in events:
                path = CFG.watch_dir / name
                if not is_image(path) or not filter_ok(path):
                    continue
                try:
                    process_new_file(path, notify=CFG.notify)
                except Exception as exc:
                    log(f"erro processando {name}: {exc!r}")
            if ignored:
                log("vigia invalidado (pasta removida?); recriando")
                if fd is not None:
                    os.close(fd)
                fd = None
                current_dir = None
    finally:
        if fd is not None:
            os.close(fd)


# ---------------------------------------------------------------- CLI

def service_main():
    global CFG, CONFIG_MTIME
    CFG = load_config()
    CONFIG_MTIME = _config_mtime()
    ensure_state_dir()
    load_seen()
    expire_pause_if_needed()
    signal.signal(signal.SIGHUP, _handle_hup)
    log(
        "iniciando captura-namer | config=" + str(DEFAULT_CONFIG_PATH)
        + " | modelos=" + "; ".join(CFG.models)
        + f" | opencode={OPENCODE_BIN}"
    )
    watch_loop()


def cmd_status():
    paused, until = pause_info()
    service = "desconhecido"
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", "captura-namer.service"],
            capture_output=True, text=True, timeout=3,
        )
        service = (proc.stdout or proc.stderr or "desconhecido").strip()
    except Exception:
        pass
    print(f"Servico: {service}")
    if paused:
        print(f"Pausa: ativa ate {format_pause_until(until)}")
    else:
        print("Pausa: inativa")
    print(f"Pasta: {CFG.watch_dir}")
    print(f"Configuracao: {DEFAULT_CONFIG_PATH}")
    print("Modelos: " + ", ".join(CFG.models))
    with state_guard():
        entries = read_history()
    renames = [e for e in entries if e.get("source") in ("auto", "manual")]
    if renames:
        last = renames[-1]
        print(f"Ultima captura: {last.get('new')} ({last.get('time')})")
    else:
        print("Ultima captura: nenhuma registrada")
    return 0


def cmd_pause(duration):
    if duration:
        try:
            seconds = parse_duration(duration)
        except ValueError as exc:
            print(f"Erro: {exc}", file=sys.stderr)
            return 2
        until = time.time() + seconds
    else:
        until = None
    with state_guard():
        write_control({"paused": True, "until": until})
    message = "Capturas novas serao ignoradas ate " + format_pause_until(until)
    print("Pausado: " + message + ".")
    notify_async("Captura Namer pausado", message)
    return 0


def cmd_resume():
    with state_guard():
        write_control({"paused": False, "until": None})
    print("Pausa removida. Capturas novas voltam a ser analisadas.")
    notify_async("Captura Namer retomado", "Capturas novas voltam a ser analisadas.")
    return 0


def cmd_history(limit):
    with state_guard():
        entries = read_history()
    rows = list(reversed(entries))
    if limit is not None:
        rows = rows[:limit]
    if not rows:
        print("Historico vazio.")
        return 0
    undone = history_undone_ids(entries)
    print(f"{'#':>3}  {'data/hora':<19}  {'origem':<7}  {'status':<9}  nome")
    for index, entry in enumerate(rows, 1):
        source = entry.get("source", "?")
        status = "desfeito" if entry.get("id") in undone else ""
        name = entry.get("new", "")
        print(f"{index:>3}  {str(entry.get('time', ''))[:19]:<19}  {source:<7}  {status:<9}  {name}")
    return 0


def cmd_undo(index=None):
    with state_guard(reload=True):
        entries = read_history()
        undone = history_undone_ids(entries)
        rows = list(reversed(entries))
        target = None
        if index is None:
            target = next(
                (e for e in rows if e.get("source") in ("auto", "manual") and e.get("id") not in undone),
                None,
            )
        else:
            if index < 1 or index > len(rows):
                print(f"Erro: indice fora do historico (1..{len(rows)})", file=sys.stderr)
                return 2
            candidate = rows[index - 1]
            if candidate.get("source") not in ("auto", "manual") or candidate.get("id") in undone:
                print("Erro: esta entrada nao e um rename ativo.", file=sys.stderr)
                return 2
            target = candidate
        if target is None:
            print("Nada para desfazer.")
            return 1
        ok, message = undo_target_locked(target)
    if ok:
        print(f"Desfeito: {message}")
        return 0
    print(f"Erro: {message}", file=sys.stderr)
    return 1


def _scan_candidates(all_images):
    candidates = []
    with state_guard(reload=True):
        for path in sorted(CFG.watch_dir.iterdir()):
            if path.name.startswith(".") or not path.is_file() or not is_image(path):
                continue
            if not all_images and not filter_ok(path):
                continue
            if looks_already_named(path):
                continue
            try:
                key = file_key(path)
            except OSError:
                continue
            known = seen.get(key)
            if known == path.name:
                continue
            if known is not None and (CFG.watch_dir / known).exists():
                continue
            candidates.append(path)
    return candidates


def cmd_scan(dry_run=False, all_images=False, notify=False, force=False):
    paused, until = pause_info()
    if paused and not force:
        print(f"Pausado ate {format_pause_until(until)}; use --force para processar mesmo assim.", file=sys.stderr)
        return 1
    if not CFG.watch_dir.is_dir():
        print(f"Pasta nao encontrada: {CFG.watch_dir}", file=sys.stderr)
        return 1
    candidates = _scan_candidates(all_images)
    if not candidates:
        print("Nenhuma captura pendente para processar.")
        return 0
    if dry_run:
        print(f"Processaria {len(candidates)} captura(s):")
        for path in candidates:
            print(f"  - {path.name}")
        return 0
    failures = []
    renamed = 0
    for index, path in enumerate(candidates, 1):
        print(f"[{index}/{len(candidates)}] {path.name}")
        result = process_new_file(path, notify=notify, ignore_filter=all_images)
        if result is None:
            failures.append(path.name)
        else:
            renamed += 1
    print(f"Concluido: {renamed} renomeada(s), {len(failures)} falha(s).")
    if failures:
        for name in failures:
            print(f"  falhou: {name}")
        if notify:
            notify_async("Scan concluido com falhas", f"{len(failures)} captura(s) sem descricao.")
    return 0 if not failures else 1


def build_parser():
    parser = argparse.ArgumentParser(
        prog="captura-namer",
        description="Organiza capturas de tela do GNOME com descricao gerada por IA.",
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("watch", help="roda o servico (usado pelo systemd)")
    sub.add_parser("status", help="mostra estado, pausa e ultima captura")
    pause = sub.add_parser("pause", help="pausa o envio de novas capturas para a IA")
    pause.add_argument("duracao", nargs="?", help="ex.: 30m, 2h, 1d (sem valor = indefinido)")
    sub.add_parser("resume", help="remove a pausa")
    history = sub.add_parser("history", help="lista o historico recente")
    history.add_argument("limite", nargs="?", type=int, default=15, help="quantidade de linhas (padrao 15)")
    undo = sub.add_parser("undo", help="desfaz um rename")
    undo.add_argument("indice", nargs="?", type=int, help="numero da linha em history (padrao: ultimo)")
    scan = sub.add_parser("scan", help="processa capturas antigas da pasta")
    scan.add_argument("--dry-run", action="store_true", help="so lista candidatos, sem chamar a IA")
    scan.add_argument("--all-images", action="store_true", help="inclui imagens fora do padrao de captura")
    scan.add_argument("--notify", action="store_true", help="mostra notificacao por captura")
    scan.add_argument("--force", action="store_true", help="ignora a pausa")
    return parser


def main(argv=None):
    global CFG, CONFIG_MTIME
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] == "watch":
        service_main()
        return 0
    parser = build_parser()
    args = parser.parse_args(argv)
    CFG = load_config()
    CONFIG_MTIME = _config_mtime()
    ensure_state_dir()
    if args.command == "status":
        return cmd_status()
    if args.command == "pause":
        return cmd_pause(args.duracao)
    if args.command == "resume":
        return cmd_resume()
    if args.command == "history":
        return cmd_history(args.limite)
    if args.command == "undo":
        return cmd_undo(args.indice)
    if args.command == "scan":
        return cmd_scan(args.dry_run, args.all_images, args.notify, args.force)
    parser.print_help()
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
