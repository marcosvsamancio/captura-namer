# captura-namer

Renomeia automaticamente novas capturas de tela de `~/Imagens/Capturas de tela`
para `YYYY-MM-DD - descrição.ext` e mostra uma notificação clicável para ajustar
o nome.

## Como funciona

- Serviço systemd de usuário: `captura-namer.service`.
- Vigia a pasta com inotify (via ctypes, sem dependências externas) em
  `close_write` / `moved_to`.
- Valida a imagem com `magick identify` antes de processar.
- Consulta modelos gratuitos de visão do OpenCode, em cadeia de fallback:
  1. `opencode/muse-ember-1.1-free`
  2. `opencode/nemotron-3.5-super-vl-free`
  3. `opencode/subq-savant-1.4-free`
  4. `opencode/hy4-flash-free`
  5. `opencode/mimo-v2.6-flash-free`
- A data vem do nome original da captura (ou do mtime); a descrição vem do modelo
  (3 a 6 palavras, em português).
- Extensão original preservada; colisão recebe sufixo ` (2)`, ` (3)`...
- Se nenhum modelo responder, o nome original é mantido (nada quebra).
- Notificação no tempo padrão do GNOME, com ação `Renomear`: clicar abre uma
  janela do `zenity` pré-preenchida com o nome; a extensão é reaplicada se você
  removê-la.
- O arquivo renomeado pelo próprio serviço não é reprocessado (controle por
  inode + birth time em `seen.tsv`).

## Arquivos

- Script: `~/.local/share/captura-namer/captura-namer.py`
- Unidade: `~/.config/systemd/user/captura-namer.service`
- Estado: `~/.local/state/captura-namer/seen.tsv`
- Histórico: `~/.local/state/captura-namer/history.jsonl`

## Comandos úteis

```bash
systemctl --user status captura-namer.service
journalctl --user -u captura-namer.service -f
systemctl --user restart captura-namer.service
tail -n 20 ~/.local/state/captura-namer/history.jsonl
```

## Trocar modelos / timeout

Os modelos padrão ficam em `MODELS` no topo do script e podem ser
sobrescritos pela variável `CAPTURA_NAMER_MODELS` (lista separada por vírgula).
`MODEL_TIMEOUT` (25 s por modelo) e `TOTAL_MODEL_BUDGET` (70 s) também ficam no
topo.

## Desfazer um rename

Cada linha de `history.jsonl` tem `old` e `new`. Para voltar um nome:

```bash
cd ~/Imagens/'Capturas de tela'
mv -- '<new>' '<old>'
```

(Se quiser desfazer, pare o serviço antes com `systemctl --user stop captura-namer`
para o evento de rename não ser processado; depois inicie com `start`.)
