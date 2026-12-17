#!/usr/bin/env python3
"""Dialogo GTK4 para renomear uma captura.

Uso: rename_dialog.py <caminho-da-imagem> <nome-atual>
Saida: novo nome completo no stdout (codigo 0), cancelado (codigo 1)
       ou GTK indisponivel (codigo 2, o chamador usa zenity).
"""

import re
import sys
from pathlib import Path


def _load_gtk():
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Gdk", "4.0")
        from gi.repository import Gdk, GLib, Gtk, Gio
        return Gdk, GLib, Gtk, Gio
    except Exception as exc:
        print(f"GTK indisponivel: {exc}", file=sys.stderr)
        return None


def _next_free(folder, base, ext, current):
    candidate = folder / f"{base}{ext}"
    n = 2
    while candidate != current and candidate.exists():
        candidate = folder / f"{base} ({n}){ext}"
        n += 1
    return candidate


def main():
    if len(sys.argv) == 2 and sys.argv[1] == "--check":
        return 0 if _load_gtk() else 2
    if len(sys.argv) != 3:
        print("uso: rename_dialog.py <imagem> <nome-atual>", file=sys.stderr)
        return 2
    image_path = Path(sys.argv[1]).expanduser()
    current_name = sys.argv[2]
    ext = Path(current_name).suffix
    base = current_name[: -len(ext)] if ext else current_name
    loaded = _load_gtk()
    if not loaded:
        return 2
    Gdk, GLib, Gtk, Gio = loaded

    app = Gtk.Application(
        application_id="io.github.marcosvsamancio.CapturaNamer.Rename",
        flags=Gio.ApplicationFlags.NON_UNIQUE,
    )
    result = {"name": None}

    def on_activate(_app):
        win = Gtk.ApplicationWindow(application=app, title="Renomear captura")
        win.set_default_size(760, 620)
        header = Gtk.HeaderBar()
        cancel = Gtk.Button(label="Cancelar")
        save = Gtk.Button(label="Salvar")
        save.add_css_class("suggested-action")
        header.pack_start(cancel)
        header.pack_end(save)
        win.set_titlebar(header)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        outer.set_margin_top(18)
        outer.set_margin_bottom(18)
        outer.set_margin_start(18)
        outer.set_margin_end(18)

        try:
            texture = Gdk.Texture.new_from_filename(str(image_path))
            picture = Gtk.Picture.new_for_paintable(texture)
            picture.set_content_fit(Gtk.ContentFit.CONTAIN)
            picture.set_size_request(700, 330)
            frame = Gtk.Frame()
            frame.set_child(picture)
            outer.append(frame)
        except Exception:
            pass

        label = Gtk.Label(label="Nome do arquivo", xalign=0)
        label.add_css_class("heading")
        outer.append(label)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        entry = Gtk.Entry()
        entry.set_text(base)
        entry.set_hexpand(True)
        entry.set_activates_default(True)
        suffix = Gtk.Label(label=ext)
        suffix.add_css_class("dim-label")
        row.append(entry)
        row.append(suffix)
        outer.append(row)

        hint = Gtk.Label(xalign=0)
        hint.set_wrap(True)
        hint.add_css_class("dim-label")
        outer.append(hint)

        error = Gtk.Label(xalign=0)
        error.set_wrap(True)
        error.add_css_class("error")
        error.set_visible(False)
        outer.append(error)

        win.set_child(outer)
        win.set_default_widget(save)

        def update_hint(*_args):
            text = entry.get_text().strip()
            error.set_visible(False)
            hint.remove_css_class("error")
            if not text:
                hint.set_text("Digite um nome para o arquivo.")
                return
            if "/" in text or "\x00" in text:
                hint.set_text("O nome nao pode conter / nem caracteres de controle.")
                hint.add_css_class("error")
                return
            direct = image_path.parent / f"{text}{ext}"
            if direct != image_path and direct.exists():
                candidate = _next_free(image_path.parent, text, ext, image_path)
                hint.set_text(f"Ja existe um arquivo com esse nome; sera salvo como {candidate.name}.")
            else:
                hint.set_text("Formato sugerido: AAAA-MM-DD - descricao. A extensao e mantida automaticamente.")

        def do_save(*_args):
            text = entry.get_text().strip()
            if not text:
                error.set_text("O nome nao pode ficar vazio.")
                error.set_visible(True)
                entry.grab_focus()
                return
            if "/" in text or "\x00" in text:
                error.set_text("O nome nao pode conter / nem caracteres de controle.")
                error.set_visible(True)
                entry.grab_focus()
                return
            if ext and text.lower().endswith(ext.lower()):
                result["name"] = text
            else:
                result["name"] = text + ext
            app.quit()

        def do_cancel(*_args):
            app.quit()

        entry.connect("changed", update_hint)
        entry.connect("activate", do_save)
        save.connect("clicked", do_save)
        cancel.connect("clicked", do_cancel)

        key = Gtk.EventControllerKey()

        def on_key(_controller, keyval, _keycode, _state):
            if keyval == Gdk.KEY_Escape:
                app.quit()
                return True
            return False

        key.connect("key-pressed", on_key)
        win.add_controller(key)
        update_hint()
        win.present()

        def focus_entry():
            entry.grab_focus()
            entry.select_region(0, -1)
            return False

        GLib.idle_add(focus_entry)

    app.connect("activate", on_activate)
    app.run(None)
    if result["name"]:
        print(result["name"])
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
