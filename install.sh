#!/usr/bin/env bash
# Instala ou atualiza o captura-namer para o usuario atual (sem root).
# Uso: ./install.sh [--no-systemd]
set -euo pipefail

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
NO_SYSTEMD=0
for arg in "$@"; do
  case "$arg" in
    --no-systemd) NO_SYSTEMD=1 ;;
    -h|--help)
      sed -n '2,6p' "$0"
      echo "  --no-systemd   nao mexe no systemd (usado em testes)"
      exit 0 ;;
    *) echo "Argumento desconhecido: $arg" >&2; exit 2 ;;
  esac
done

HOME_DIR="${HOME:?HOME nao definido}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME_DIR/.config}"
DATA_DIR="$HOME_DIR/.local/share/captura-namer"
BIN_DIR="$HOME_DIR/.local/bin"
CONFIG_DIR="$CONFIG_HOME/captura-namer"
SYSTEMD_DIR="$CONFIG_HOME/systemd/user"

say() { printf '%s\n' "$*"; }
warn() { printf 'AVISO: %s\n' "$*" >&2; }

# --- dependencias -----------------------------------------------------------
missing=()
have_cmd() { command -v "$1" >/dev/null 2>&1; }
have_cmd python3 || missing+=("python3")
have_cmd notify-send || missing+=("notify-send (pacote libnotify)")
have_cmd magick || missing+=("magick (pacote ImageMagick)")
if ! have_cmd opencode && [ ! -x "$HOME_DIR/.opencode/bin/opencode" ]; then
  missing+=("opencode (OpenCode CLI)")
fi
if [ "${#missing[@]}" -gt 0 ]; then
  echo "Faltam dependencias obrigatorias:" >&2
  printf '  - %s\n' "${missing[@]}" >&2
  cat >&2 <<'EOF'

Em Fedora, instale com:
  sudo dnf install git python3 libnotify imagemagick zenity
Para o dialogo GTK (opcional, senao usa zenity):
  sudo dnf install python3-gobject gtk4 libadwaita
O OpenCode CLI precisa estar instalado e autenticado (teste: opencode models).
Depois rode ./install.sh novamente.
EOF
  exit 1
fi

if ! have_cmd zenity && ! python3 -c 'import gi; gi.require_version("Gtk","4.0"); gi.require_version("Adw","1")' >/dev/null 2>&1; then
  warn "nem zenity nem GTK4/libadwaita foram encontrados; a janela de renomear nao vai abrir."
fi

# --- descobre a pasta de capturas ------------------------------------------
pictures_dir=""
if have_cmd xdg-user-dir; then
  pictures_dir="$(xdg-user-dir PICTURES 2>/dev/null || true)"
fi
if [ -z "$pictures_dir" ] || [ "$pictures_dir" = "$HOME_DIR" ]; then
  pictures_dir="$HOME_DIR/Imagens"
fi
watch_dir=""
if [ -d "$pictures_dir/Capturas de tela" ]; then
  watch_dir="$pictures_dir/Capturas de tela"
elif [ -d "$pictures_dir/Screenshots" ]; then
  watch_dir="$pictures_dir/Screenshots"
elif [[ "${LANG:-}" == pt* ]]; then
  watch_dir="$pictures_dir/Capturas de tela"
  mkdir -p "$watch_dir"
elif [ -d "$pictures_dir" ]; then
  watch_dir="$pictures_dir/Screenshots"
  mkdir -p "$watch_dir"
else
  watch_dir="$pictures_dir/Capturas de tela"
  mkdir -p "$watch_dir"
fi
say "Pasta de capturas: $watch_dir"

# --- copia arquivos ---------------------------------------------------------
install -d "$DATA_DIR" "$BIN_DIR" "$CONFIG_DIR"
install -m 0755 "$REPO_DIR/captura-namer.py" "$DATA_DIR/captura-namer.py"
if [ -f "$REPO_DIR/rename_dialog.py" ]; then
  install -m 0755 "$REPO_DIR/rename_dialog.py" "$DATA_DIR/rename_dialog.py"
fi
[ -f "$REPO_DIR/README.md" ] && install -m 0644 "$REPO_DIR/README.md" "$DATA_DIR/README.md"
[ -f "$REPO_DIR/config.example.toml" ] && install -m 0644 "$REPO_DIR/config.example.toml" "$DATA_DIR/config.example.toml"
install -d "$SYSTEMD_DIR"
install -m 0644 "$REPO_DIR/systemd/captura-namer.service" "$SYSTEMD_DIR/captura-namer.service"
ln -sfn "$DATA_DIR/captura-namer.py" "$BIN_DIR/captura-namer"
say "Arquivos instalados em $DATA_DIR"
say "Atalho de linha de comando: $BIN_DIR/captura-namer"

# --- configuracao (nao sobrescreve) ---------------------------------------
if [ -f "$CONFIG_DIR/config.toml" ]; then
  say "Mantendo configuracao existente: $CONFIG_DIR/config.toml"
elif [ -f "$REPO_DIR/config.example.toml" ]; then
  escaped_watch="$(printf '%s' "$watch_dir" | sed 's/[&|]/\\&/g')"
  sed "s|@WATCH_DIR@|$escaped_watch|g" "$REPO_DIR/config.example.toml" > "$CONFIG_DIR/config.toml"
  say "Configuracao criada: $CONFIG_DIR/config.toml"
fi

# --- systemd de usuario ----------------------------------------------------
if [ "$NO_SYSTEMD" -eq 1 ]; then
  say "--no-systemd: pulando systemctl --user"
else
  if ! have_cmd systemctl; then
    warn "systemctl nao encontrado; inicie o captura-namer.py manualmente."
  else
    systemctl --user daemon-reload
    systemctl --user enable captura-namer.service
    systemctl --user restart captura-namer.service
    sleep 1
    if systemctl --user is-active --quiet captura-namer.service; then
      say "Servico captura-namer.service ativo e habilitado no login."
    else
      warn "servico nao ficou ativo; veja: journalctl --user -u captura-namer.service -n 30"
    fi
  fi
fi

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) say "Nota: $BIN_DIR nao esta no PATH; use o caminho completo $BIN_DIR/captura-namer" ;;
esac

say "Pronto. Logs: journalctl --user -u captura-namer.service -f"
