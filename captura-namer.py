#!/usr/bin/env python3
"""Renomeia capturas de tela novas com data + descricao curta gerada por IA.

Roda como servico systemd de usuario. Vigia a pasta de capturas com inotify
(via ctypes, sem dependencia externa), chama o OpenCode com modelos gratuitos
de visao, renomeia o arquivo e mostra uma notificacao clicavel para ajuste
manual do nome. Guarda estado/historico em ~/.local/state/captura-namer.
"""

import ctypes
import ctypes.util
import datetime
import json
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

HOME = Path.home()

def _env_path(name, default):
    value = os.environ.get(name)
    return Path(value).expanduser() if value else default

WATCH_DIR = _env_path("CAPTURA_NAMER_WATCH_DIR", HOME / "Imagens" / "Capturas de tela")
STATE_DIR = _env_path("CAPTURA_NAMER_STATE_DIR", HOME / ".local" / "state" / "captura-namer")
SEEN_FILE = STATE_DIR / "seen.tsv"
HISTORY_FILE = STATE_DIR / "history.jsonl"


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

MODELS = [
    m.strip()
    for m in os.environ.get(
        "CAPTURA_NAMER_MODELS",
        ",".join(
            [
                "opencode/muse-ember-1.1-free",
                "opencode/nemotron-3.5-super-vl-free",
                "opencode/subq-savant-1.4-free",
                "opencode/hy4-flash-free",
                "opencode/mimo-v2.6-flash-free",
            ]
        ),
    ).split(",")
    if m.strip()
]

MODEL_TIMEOUT = 25          # segundos por modelo
TOTAL_MODEL_BUDGET = 70     # segundos para toda a cadeia
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}

APP_NAME = "Captura Namer"
NOTIFY_TITLE = "Captura renomeada"
NOTIFY_ACTION = "Renomear"
NOTIFY_ACTION_KEY = "default"

PROMPT = (
    "Analise a imagem e responda APENAS com uma descricao curta em portugues "
    "(de 3 a 6 palavras) do conteudo da captura. Texto simples, sem pontuacao "
    "final, sem aspas e sem prefixos como 'Captura de tela'. "
    "Exemplo: Janela do terminal com erro de compilacao"
)

REFUSAL_RE = re.compile(
    r"^\s*(?:nao|não)\s+consigo\s+(?:visualizar|ver|analisar|processar)\s+"
    r"(?:a\s+)?(?:imagem|imagens)\b"
    r"|(?:nao|não)\s+suporta\s+(?:entrada\s+de\s+)?imagens?\b"
    r"|modelo\s+(?:nao|não)\s+suporta\b"
    r"|^\s*erro\s*:\s*este\s+modelo\b",
    re.IGNORECASE,
)

seen = {}
state_lock = threading.Lock()
dialog_lock = threading.Lock()


def log(msg):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


# ---------------------------------------------------------------- estado

def load_seen():
    seen.clear()
    try:
        with open(SEEN_FILE, encoding="utf-8") as fh:
            for line in fh:
                parts = line.rstrip("\n").split("\t", 1)
                if len(parts) == 2 and parts[0] and parts[1]:
                    seen[parts[0]] = parts[1]
    except FileNotFoundError:
        pass
    except Exception as exc:
        log(f"aviso: nao foi possivel ler {SEEN_FILE}: {exc!r}")


def save_seen():
    tmp = SEEN_FILE.with_name(SEEN_FILE.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        for key, name in seen.items():
            fh.write(f"{key}\t{name}\n")
    os.replace(tmp, SEEN_FILE)


def set_seen(key, name):
    """Chamar com state_lock adquirido."""
    seen[key] = name
    try:
        save_seen()
    except Exception as exc:
        log(f"aviso: falha ao salvar estado: {exc!r}")


def file_key(path):
    st = path.stat()
    btime = 0
    try:
        proc = subprocess.run(
            ["stat", "-c", "%W", str(path)],
            capture_output=True, text=True, timeout=3,
        )
        if proc.returncode == 0:
            btime = int(proc.stdout.strip() or 0)
    except Exception:
        btime = 0
    return f"{st.st_ino}:{btime}" if btime > 0 else str(st.st_ino)


def record_history(old, new, source, model=None, **extra):
    entry = {
        "time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "old": old,
        "new": new,
        "source": source,
    }
    if model:
        entry["model"] = model
    entry.update(extra)
    try:
        with open(HISTORY_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as exc:
        log(f"aviso: falha ao gravar historico: {exc!r}")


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

def ask_model(image):
    start = time.monotonic()
    for model in MODELS:
        remaining = TOTAL_MODEL_BUDGET - (time.monotonic() - start)
        if remaining <= 3:
            break
        cmd = [
            OPENCODE_BIN, "run", "--archived", "--format", "json",
            "-m", model, "-f", str(image), PROMPT,
        ]
        try:
            proc = subprocess.run(
                cmd, cwd=str(STATE_DIR), capture_output=True, text=True,
                timeout=min(MODEL_TIMEOUT, remaining),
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


def capture_date(path):
    match = re.search(r"(\d{4})-(\d{2})-(\d{2})", path.name)
    if match:
        try:
            datetime.date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            return match.group(0)
        except ValueError:
            pass
    return datetime.datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")


def unique_target(stem, ext, exclude=None):
    candidate = WATCH_DIR / f"{stem}{ext}"
    n = 2
    while candidate != exclude and candidate.exists():
        candidate = WATCH_DIR / f"{stem} ({n}){ext}"
        n += 1
    return candidate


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
    base = name[: -len(ext)].strip().strip(".")
    if not base:
        return None
    name = base + ext
    if len(name) > 200:
        name = name[: 200 - len(ext)].rstrip() + ext
    return name


# ---------------------------------------------------------------- acoes

def notify_async(title, body, icon=None):
    cmd = [NOTIFY_BIN, f"--app-name={APP_NAME}"]
    if icon:
        cmd.append(f"--icon={icon}")
    cmd += [title, body]
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        log(f"falha ao notificar: {exc!r}")


def notification_worker(path):
    cmd = [
        NOTIFY_BIN, f"--app-name={APP_NAME}", f"--icon={path}",
        "-A", f"{NOTIFY_ACTION_KEY}={NOTIFY_ACTION}", "-w",
        NOTIFY_TITLE, path.name,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except OSError as exc:
        log(f"falha ao mostrar notificacao: {exc!r}")
        return
    action = (proc.stdout or "").strip().splitlines()
    action = action[-1].strip() if action else ""
    if action in (NOTIFY_ACTION_KEY, "0"):
        prompt_rename(path)


def prompt_rename(path):
    with dialog_lock:
        if not path.exists():
            log(f"ignorando clique: arquivo nao existe mais: {path.name}")
            return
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
            log(f"falha ao abrir janela de renomear: {exc!r}")
            return
        if proc.returncode != 0:
            return
        ext = path.suffix
        new_name = sanitize_manual_name(proc.stdout, ext)
        if not new_name:
            log("nome invalido informado na janela; nada alterado")
            return
        stem = new_name[: -len(ext)]
        with state_lock:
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
            record_history(path.name, target.name, "manual")
        log(f"renomeado manualmente: {path.name} -> {target.name}")
        notify_async("Nome atualizado", target.name, icon=target)


def start_notification(path):
    thread = threading.Thread(
        target=notification_worker, args=(path,), daemon=True,
        name=f"notify-{path.stem}",
    )
    thread.start()


def process_new_file(path):
    path = Path(path)
    if path.name.startswith(".") or path.suffix.lower() not in IMAGE_EXTS:
        return
    if not path.is_file():
        return
    try:
        key = file_key(path)
    except FileNotFoundError:
        return
    with state_lock:
        known = seen.get(key)
    if known == path.name:
        return
    if known is not None and (WATCH_DIR / known).exists():
        log(f"ignorando {path.name}: mesmo inode de {known}")
        return
    if not wait_until_ready(path):
        log(f"arquivo nao ficou pronto (invalido ou incompleto): {path.name}")
        return
    try:
        key = file_key(path)
    except FileNotFoundError:
        return
    with state_lock:
        known = seen.get(key)
        if known == path.name:
            return
        set_seen(key, path.name)
    desc, model = ask_model(path)
    if not desc:
        log(f"nenhum modelo descreveu {path.name}; mantendo nome original")
        return
    date = capture_date(path)
    stem = f"{date} - {desc}"
    ext = path.suffix
    target = None
    with state_lock:
        if not path.exists():
            return
        target = unique_target(stem, ext, exclude=path)
        if target == path:
            return
        try:
            os.rename(path, target)
        except OSError as exc:
            log(f"falha ao renomear {path.name}: {exc!r}")
            return
        set_seen(key, target.name)
        record_history(path.name, target.name, "auto", model=model)
    log(f"renomeado: {path.name} -> {target.name} (modelo {model})")
    start_notification(target)


# ---------------------------------------------------------------- inotify

IN_CLOSE_WRITE = 0x00000008
IN_MOVED_TO = 0x00000080
IN_ISDIR = 0x40000000
IN_IGNORED = 0x00008000
IN_ONLYDIR = 0x01000000


def watch_loop():
    libc_path = ctypes.util.find_library("c") or "libc.so.6"
    libc = ctypes.CDLL(libc_path, use_errno=True)
    libc.inotify_init1.argtypes = [ctypes.c_int]
    libc.inotify_init1.restype = ctypes.c_int
    libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    libc.inotify_add_watch.restype = ctypes.c_int

    while True:
        if not WATCH_DIR.is_dir():
            log(f"pasta nao encontrada: {WATCH_DIR}; aguardando...")
            time.sleep(5)
            continue
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
        wd = libc.inotify_add_watch(
            fd, os.fsencode(str(WATCH_DIR)),
            IN_CLOSE_WRITE | IN_MOVED_TO | IN_ONLYDIR,
        )
        if wd < 0:
            err = ctypes.get_errno()
            os.close(fd)
            log(f"falha ao vigiar {WATCH_DIR}: {os.strerror(err)}; tentando de novo em 5s")
            time.sleep(5)
            continue
        log(f"vigilando: {WATCH_DIR}")
        try:
            while True:
                readable, _, _ = select.select([fd], [], [], 1.0)
                if not readable:
                    if not WATCH_DIR.is_dir():
                        log("pasta de capturas desapareceu; recriando vigia")
                        break
                    continue
                try:
                    data = os.read(fd, 65536)
                except BlockingIOError:
                    continue
                if not data:
                    break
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
                    path = WATCH_DIR / name
                    if path.suffix.lower() not in IMAGE_EXTS:
                        continue
                    try:
                        process_new_file(path)
                    except Exception as exc:
                        log(f"erro processando {name}: {exc!r}")
                if ignored:
                    log("vigia invalidado (pasta removida?); recriando")
                    break
        finally:
            os.close(fd)
        time.sleep(1)


def main():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    load_seen()
    log(
        "iniciando captura-namer | modelos=" + "; ".join(MODELS)
        + f" | opencode={OPENCODE_BIN}"
    )
    watch_loop()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
