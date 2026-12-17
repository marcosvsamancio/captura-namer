# captura-namer

Renomeia automaticamente novas capturas de tela do GNOME para
`AAAA-MM-DD - descrição.ext`, usando modelos gratuitos de visão do
[OpenCode](https://opencode.ai) para descrever a imagem, e mostra uma
notificação com ações para ajustar o nome, abrir o arquivo ou desfazer.

Exemplo: `Captura de tela de 2026-12-17 12-14-14.png` vira
`2026-12-17 - Janela do terminal com erro de compilação.png`.

## O que ele faz

- Roda como **serviço systemd do usuário** (`captura-namer.service`), sem root.
- Vigia a pasta de capturas com **inotify** (via ctypes, sem dependências
  externas) e espera o arquivo terminar de ser escrito.
- Valida a imagem com `magick identify` antes de processar.
- **Só processa capturas novas** que casam com o padrão do GNOME em pt_BR
  (`Captura de tela de AAAA-MM-DD HH-MM-SS.*`). Imagens copiadas ou salvas
  manualmente na pasta (ex.: `logo.png`) são ignoradas.
- Consulta modelos gratuitos de visão do OpenCode em cadeia de fallback:
  1. `opencode/muse-ember-1.1-free`
  2. `opencode/nemotron-3.5-super-vl-free`
  3. `opencode/subq-savant-1.4-free`
  4. `opencode/hy4-flash-free`
  5. `opencode/mimo-v2.6-flash-free`
- A data vem do nome original da captura (ou da data de modificação); a
  descrição vem do modelo (3 a 6 palavras, em português).
- **Extensão original sempre preservada.** Em colisão de nome, usa sufixo
  ` (2)`, ` (3)`, etc.
- Se nenhum modelo descrever a imagem, **mantém o nome original** e mostra uma
  notificação com **Tentar novamente** e **Abrir**.
- O arquivo renomeado pelo próprio serviço não é reprocessado (controle por
  inode + data de criação em `seen.tsv`).

### Notificações

- **Captura renomeada** — ações: **Renomear** (abre a janela de ajuste),
  **Abrir** (abre no visualizador padrão) e **Desfazer** (restaura o nome
  anterior).
- **Nome atualizado** — depois do rename manual, ações **Abrir** e **Desfazer**.
- **Não consegui descrever a captura** — ações **Tentar novamente** e
  **Abrir**.

A janela de renomear é um diálogo próprio em **GTK4/libadwaita** com miniatura
da imagem, nome pré-preenchido, extensão fixa e aviso de colisão. Se o GTK não
estiver instalado, cai automaticamente para o `zenity`.

## Pré-requisitos

Linux com GNOME (ou outro ambiente com `notify-send`), Python 3.11+ e:

| Distro | Comando |
|---|---|
| Fedora | `sudo dnf install git python3 libnotify imagemagick zenity python3-gobject gtk4 libadwaita` |
| Ubuntu/Debian | `sudo apt install git python3 python3-tomllib libnotify-bin imagemagick zenity python3-gi gir1.2-gtk-4.0 gir1.2-adw-1` |
| Arch | `sudo pacman -S git python libnotify imagemagick zenity python-gobject gtk4 libadwaita` |

O `zenity`, `gtk4` e `libadwaita` são opcionais (a janela de ajuste é o único
lugar que os usa). O restante é obrigatório.

Também é preciso ter o **OpenCode CLI** instalado e autenticado, com os
modelos gratuitos funcionando. Teste com:

```bash
opencode models
```

## Instalação em um computador novo

```bash
git clone https://github.com/marcosvsamancio/captura-namer.git ~/Projetos/captura-namer
cd ~/Projetos/captura-namer
./install.sh
```

O `install.sh`:

1. avisa se falta alguma dependência obrigatória, com o comando de instalação;
2. copia os arquivos para `~/.local/share/captura-namer/`;
3. cria o atalho `~/.local/bin/captura-namer`;
4. instala a unidade em `~/.config/systemd/user/`;
5. cria `~/.config/captura-namer/config.toml` na primeira vez (detecta sua
   pasta de capturas) e **nunca sobrescreve** esse arquivo depois;
6. ativa e inicia o `captura-namer.service`.

Se `~/.local/bin` não estiver no seu `PATH`, use o caminho completo
`~/.local/bin/captura-namer` ou adicione ao `~/.bashrc`:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

### Atualizar

```bash
cd ~/Projetos/captura-namer
git pull
./install.sh
```

O instalador reinicia o serviço e preserva sua configuração, histórico e
capturas.

## Configuração

Arquivo: `~/.config/captura-namer/config.toml` (veja
`config.example.toml` para todos os campos).

- `watch_dir` — pasta vigiada (padrão `~/Imagens/Capturas de tela`).
- `state_dir` — estado e histórico (padrão `~/.local/state/captura-namer`).
- `models` — lista de modelos, tentados na ordem.
- `model_timeout` / `total_model_budget` — segundos por modelo (25) e para a
  cadeia inteira (70).
- `name_template` — formato do nome; `{date}` e `{desc}`. A extensão original é
  sempre acrescentada no final.
- `only_screenshot_names` / `screenshot_pattern` — filtro de falsos positivos.
  Em GNOME em inglês, por exemplo, troque o padrão por
  `'^Screenshot from \d{4}-\d{2}-\d{2} \d{2}-\d{2}-\d{2}.*\.(?:png|jpe?g|webp)$'`.
- `notify` / `notify_on_failure` — liga/desliga notificações.
- `dialog_backend` — `auto`, `gtk` ou `zenity`.

**Recarregar sem reiniciar:** o serviço percebe sozinho quando o arquivo muda
(em até ~1 s). Também é possível forçar com:

```bash
systemctl --user reload captura-namer.service
```

Se o arquivo tiver erro de sintaxe, o serviço registra um aviso no log e mantém
a última configuração válida. Mudanças em `state_dir` só valem depois de
`systemctl --user restart captura-namer.service`.

## Comandos úteis

```bash
captura-namer status            # estado do serviço, pausa, pasta, modelos, último rename
captura-namer pause             # pausa indefinidamente (ignora capturas novas)
captura-namer pause 30m         # pausa por 30 minutos (aceita 30s, 2h, 1d)
captura-namer resume            # volta a processar capturas novas
captura-namer history [N]       # histórico (padrão: últimas 15)
captura-namer undo              # desfaz o último rename ainda ativo
captura-namer undo 3            # desfaz a entrada nº 3 do histórico
captura-namer scan --dry-run    # lista capturas antigas pendentes, sem chamar IA
captura-namer scan              # processa as capturas antigas pendentes
captura-namer scan --notify     # igual ao anterior, com notificação por item
captura-namer scan --all-images # inclui imagens fora do padrão de captura
captura-namer scan --force      # processa mesmo durante uma pausa
```

- **Pausa/privacidade:** enquanto pausado, capturas novas são ignoradas sem
  chamar a IA, sem renomear e sem notificar. Quando a pausa termina, capturas
  antigas não são processadas sozinhas — use `scan` se quiser.
- **`undo`** só desfaz se o arquivo atual ainda existir, restaura o nome
  original (com ` (2)` se o nome já estiver ocupado) e registra a ação no
  histórico. Também funciona pelo botão **Desfazer** da notificação.
- **`scan`** é para capturas antigas que ficaram com o nome original.

## Logs e diagnóstico

```bash
systemctl --user status captura-namer.service
journalctl --user -u captura-namer.service -f
systemctl --user restart captura-namer.service   # depois de mudar state_dir
```

Arquivos:

- Código instalado: `~/.local/share/captura-namer/`
- Atalho: `~/.local/bin/captura-namer`
- Unidade systemd: `~/.config/systemd/user/captura-namer.service`
- Configuração: `~/.config/captura-namer/config.toml`
- Estado: `~/.local/state/captura-namer/` (`seen.tsv`, `history.jsonl`,
  `control.json`)

## Desinstalar

```bash
systemctl --user disable --now captura-namer.service
rm -f ~/.config/systemd/user/captura-namer.service ~/.local/bin/captura-namer
rm -rf ~/.local/share/captura-namer ~/.config/captura-namer
# opcional: remover ~/.local/state/captura-namer (histórico) e
# ~/.local/share/applications/... se existir
systemctl --user daemon-reload
```

Suas capturas de tela não são tocadas.

## O que não vai para o GitHub

O repositório contém apenas o programa, o instalador, a unidade systemd e a
documentação. **Nunca** são enviados: capturas de tela, histórico
(`history.jsonl`), `seen.tsv`, sua `config.toml` pessoal, credenciais do
OpenCode ou `__pycache__` (veja `.gitignore`).

## Limitações conhecidas

- O filtro assume nomes de captura do GNOME; em outro idioma ou outro app de
  captura, ajuste `screenshot_pattern` ou rode `captura-namer scan
  --all-images` para casos pontuais.
- No GNOME, a notificação fica no painel até ser dispensada, então cada
  notificação deixa um processo `notify-send -w` leve aguardando clique.
