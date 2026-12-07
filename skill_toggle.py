"""Windows notification-area interface for Skill Toggle."""

import ctypes
import errno
import logging
import msvcrt
import os
import queue
import subprocess
import sys
import tkinter as tk
import winreg
from concurrent.futures import ThreadPoolExecutor
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from skill_store import SkillError, SkillStore


# The shortcut uses the base pythonw.exe directly because some venv launchers
# start the console interpreter. Load the dependencies installed by setup.cmd.
if sys.prefix == sys.base_prefix:
    dependencies = Path(__file__).resolve().parent / ".venv" / "Lib" / "site-packages"
    if dependencies.is_dir():
        sys.path.insert(1, str(dependencies))

import pystray
from PIL import Image, ImageDraw


APP_NAME = "Skill Toggle"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "SkillToggle"


class StartupRegistration:
    def __init__(self, pythonw, script):
        self.command = subprocess.list2cmdline([str(pythonw), "-E", "-s", str(script)])
        legacy_pythonw = script.parent / ".venv" / "Scripts" / "pythonw.exe"
        self.legacy_command = subprocess.list2cmdline([str(legacy_pythonw), str(script)])

    def _registered_command(self):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                value, kind = winreg.QueryValueEx(key, RUN_VALUE)
        except FileNotFoundError:
            return None
        return value if kind == winreg.REG_SZ else None

    def enabled(self):
        return self._registered_command() == self.command

    def upgrade_launcher(self):
        if self._registered_command() == self.legacy_command:
            self.set_enabled(True)

    def set_enabled(self, enabled):
        if enabled:
            if len(self.command) > 260:
                raise SkillError("The launcher path is too long for Windows startup. Move the app to a shorter path and run setup again.")
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, access=winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, self.command)
        else:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                    winreg.DeleteValue(key, RUN_VALUE)
            except FileNotFoundError:
                pass


def tray_image():
    image = Image.new("RGBA", (64, 64))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((4, 4, 59, 59), radius=13, fill="#153344")
    draw.rounded_rectangle((13, 21, 50, 42), radius=10, fill="#87e0b5")
    draw.ellipse((32, 24, 47, 39), fill="#153344")
    return image


def create_tk_root():
    # Some portable Windows Python builds lose Tcl's search path inside a venv.
    tcl_directory = Path(sys.base_prefix) / "tcl"
    for variable, name, marker in (
        ("TCL_LIBRARY", f"tcl{tk.TclVersion}", "init.tcl"),
        ("TK_LIBRARY", f"tk{tk.TkVersion}", "tk.tcl"),
    ):
        library = tcl_directory / name
        if (library / marker).is_file():
            os.environ.setdefault(variable, str(library))
    root = tk.Tk()
    root.withdraw()
    return root


def startup_registration():
    return StartupRegistration(Path(sys.base_prefix) / "pythonw.exe", Path(__file__).resolve())


def verify_launch_setup():
    root = create_tk_root()
    root.destroy()
    startup_registration().upgrade_launcher()


class TrayApp:
    def __init__(self, store, startup):
        self.store = store
        self.state = store.state
        self.startup = startup
        self.start_with_windows = startup.enabled()
        self.actions = queue.SimpleQueue()
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="skill-toggle")
        self.pending = None
        self.pending_status = ""
        self.settings = None
        self.root = create_tk_root()
        self.icon = pystray.Icon("skill-toggle", tray_image(), APP_NAME, self._menu())

    @property
    def busy(self):
        return self.pending is not None

    @property
    def needs_recovery(self):
        return self.state.transaction is not None

    def _enqueue(self, action, *args):
        def callback(icon, item):
            self.actions.put((action, args))
        return callback

    def _menu(self):
        item = pystray.MenuItem

        def pack_item(pack):
            # Win32 menu labels interpret '&' as a keyboard mnemonic.
            return item(pack.name.replace("&", "&&"), self._enqueue(self.toggle_pack, pack.id),
                        checked=lambda _item: pack.enabled, enabled=lambda _item: not (self.busy or self.needs_recovery))

        entries = [pack_item(pack) for pack in self.state.packs]
        if entries:
            entries.append(pystray.Menu.SEPARATOR)
        if self.needs_recovery:
            entries.append(item("Retry Recovery", self._enqueue(self.retry_recovery), enabled=not self.busy))
        entries.extend((
            item("Settings", self._enqueue(self.show_settings), default=True),
            item("Start with Windows", self._enqueue(self.toggle_startup),
                 checked=lambda _item: self.start_with_windows, enabled=not self.busy),
            item("Quit", self._enqueue(self.quit), enabled=not self.busy),
        ))
        return pystray.Menu(*entries)

    def _refresh(self):
        self.icon.menu = self._menu()
        if self.settings is not None:
            self.settings.refresh()

    def run(self):
        self.icon.run_detached()
        self.root.after(50, self._poll)
        if self.needs_recovery:
            self.retry_recovery()
        try:
            self.root.mainloop()
        finally:
            self.icon.stop()
            self.worker.shutdown()
            self.root.destroy()

    def _poll(self):
        # Both Tk widgets and action dispatch live on the Tk thread.
        self.root.after(50, self._poll)
        while True:
            try:
                action, args = self.actions.get_nowait()
            except queue.Empty:
                break
            action(*args)
        if self.pending is None or not self.pending.done():
            return
        completed = self.pending
        self.pending = None
        self.pending_status = ""
        self.state = self.store.state
        try:
            completed.result()
            self.start_with_windows = self.startup.enabled()
        except (OSError, SkillError) as error:
            self._refresh()
            self._show_error(error)
        except Exception as error:
            logging.exception("Unexpected background operation failure")
            self._refresh()
            self._show_error(error)
        else:
            self._refresh()

    def _show_error(self, error):
        logging.warning("%s", error)
        parent = self.settings.window if self.settings is not None else self.root
        messagebox.showerror(APP_NAME, str(error), parent=parent)

    def submit(self, status, operation, *args):
        if self.busy:
            return
        self.pending_status = status
        self.pending = self.worker.submit(operation, *args)
        self._refresh()

    def toggle_pack(self, pack_id):
        if self.busy or self.needs_recovery:
            return
        pack = next((pack for pack in self.state.packs if pack.id == pack_id), None)
        if pack is not None:
            status = f"Switching {pack.name} {'off' if pack.enabled else 'on'}…"
            self.submit(status, self.store.set_enabled, pack_id, not pack.enabled)

    def retry_recovery(self):
        self.submit("Recovering the interrupted operation…", self.store.recover)

    def toggle_startup(self):
        self.submit("Updating Windows startup…", self.startup.set_enabled, not self.start_with_windows)

    def show_settings(self):
        if self.settings is None:
            self.settings = SettingsWindow(self)
        self.settings.window.deiconify()
        self.settings.window.lift()
        self.settings.window.focus_force()

    def quit(self):
        if not self.busy:
            self.root.quit()


class SettingsWindow:
    def __init__(self, app):
        self.app = app
        self.window = tk.Toplevel(app.root)
        self.window.title(f"{APP_NAME} Settings")
        self.window.minsize(650, 375)
        self.window.protocol("WM_DELETE_WINDOW", self.window.withdraw)

        body = ttk.Frame(self.window, padding=16)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(3, weight=1)

        ttk.Label(body, text="Skills destination").grid(row=0, column=0, sticky="w")
        self.destination = tk.StringVar()
        ttk.Entry(body, textvariable=self.destination, state="readonly").grid(row=1, column=0, sticky="ew", pady=(4, 14))
        self.destination_button = ttk.Button(body, text="Browse…", command=self.browse_destination)
        self.destination_button.grid(row=1, column=1, padx=(8, 0), pady=(4, 14))

        ttk.Label(body, text="Skill packs").grid(row=2, column=0, sticky="w", pady=(0, 4))
        self.table = ttk.Treeview(body, columns=("name", "state", "source"), show="headings", selectmode="browse", height=7)
        for name, title, width in (("name", "Pack", 170), ("state", "Status", 70), ("source", "Source folder", 350)):
            self.table.heading(name, text=title)
            self.table.column(name, width=width, stretch=name == "source")
        self.table.grid(row=3, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(body, orient="vertical", command=self.table.yview)
        vertical.grid(row=3, column=1, sticky="nsw")
        horizontal = ttk.Scrollbar(body, orient="horizontal", command=self.table.xview)
        horizontal.grid(row=4, column=0, sticky="ew")
        self.table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.table.bind("<<TreeviewSelect>>", self.update_buttons)

        buttons = ttk.Frame(body)
        buttons.grid(row=5, column=0, sticky="w", pady=(10, 8))
        self.add_button = ttk.Button(buttons, text="Add Pack…", command=self.add_pack)
        self.rename_button = ttk.Button(buttons, text="Rename…", command=self.rename_pack)
        self.source_button = ttk.Button(buttons, text="Change Source…", command=self.browse_source)
        self.remove_button = ttk.Button(buttons, text="Remove Pack", command=self.remove_pack)
        for button in (self.add_button, self.rename_button, self.source_button, self.remove_button):
            button.pack(side="left", padx=(0, 6))

        footer = ttk.Frame(body)
        footer.grid(row=6, column=0, columnspan=2, sticky="ew")
        self.startup = tk.BooleanVar()
        self.startup_button = ttk.Checkbutton(footer, text="Start with Windows", variable=self.startup, command=app.toggle_startup)
        self.startup_button.pack(side="left")
        self.retry_button = ttk.Button(footer, text="Retry Recovery", command=app.retry_recovery)
        ttk.Button(footer, text="Close", command=self.window.withdraw).pack(side="right")
        self.status = tk.StringVar()
        ttk.Label(body, textvariable=self.status, wraplength=600).grid(row=7, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.refresh()

    def selected_pack(self):
        selected = self.table.selection()
        if not selected:
            return None
        return next((pack for pack in self.app.state.packs if pack.id == selected[0]), None)

    def update_buttons(self, _event=None):
        editable = not (self.app.busy or self.app.needs_recovery)
        selected = self.selected_pack()
        toggleable = editable and selected is not None
        for button, enabled in (
            (self.destination_button, editable and all(not pack.enabled for pack in self.app.state.packs)),
            (self.add_button, editable),
            (self.rename_button, toggleable),
            (self.source_button, toggleable and not selected.enabled),
            (self.remove_button, toggleable and not selected.enabled),
            (self.startup_button, not self.app.busy),
            (self.retry_button, not self.app.busy),
        ):
            button.state(["!disabled"] if enabled else ["disabled"])

    def refresh(self):
        self.destination.set(self.app.state.destination)
        self.startup.set(self.app.start_with_windows)
        before = self.table.selection()
        self.table.delete(*self.table.get_children())
        for pack in self.app.state.packs:
            status = "On" if pack.enabled else "Off"
            if self.app.needs_recovery and self.app.state.transaction.pack_id == pack.id:
                status = "Recovery"
            self.table.insert("", "end", iid=pack.id, values=(pack.name, status, pack.source))
        if before and self.table.exists(before[0]):
            self.table.selection_set(before[0])
        if self.app.needs_recovery:
            self.retry_button.pack(side="left", padx=(12, 0))
        else:
            self.retry_button.pack_forget()
        self.status.set(self.app.pending_status or (
            "Resolve the interrupted operation before changing packs or paths." if self.app.needs_recovery else ""
        ))
        self.update_buttons()

    def _browse(self, title, current=None):
        options = {"title": title, "parent": self.window, "mustexist": True}
        if current and Path(current).is_dir():
            options["initialdir"] = current
        return filedialog.askdirectory(**options)

    def browse_destination(self):
        path = self._browse("Choose the skills destination", self.app.state.destination)
        if path:
            self.app.submit("Saving the destination…", self.app.store.set_destination, path)

    def add_pack(self):
        name = simpledialog.askstring("Add Pack", "Pack name", parent=self.window)
        if not name:
            return
        path = self._browse("Choose the pack's source folder")
        if path:
            self.app.submit("Adding the pack…", self.app.store.add_pack, name, path)

    def rename_pack(self):
        pack = self.selected_pack()
        if pack is None:
            return
        name = simpledialog.askstring("Rename Pack", "Pack name", initialvalue=pack.name, parent=self.window)
        if name is not None:
            self.app.submit("Renaming the pack…", self.app.store.rename_pack, pack.id, name)

    def browse_source(self):
        pack = self.selected_pack()
        if pack is None:
            return
        path = self._browse("Choose the pack's source folder", pack.source)
        if path:
            self.app.submit("Saving the source…", self.app.store.set_source, pack.id, path)

    def remove_pack(self):
        pack = self.selected_pack()
        if pack is not None:
            self.app.submit("Removing the pack…", self.app.store.remove_pack, pack.id)


def _lock_instance(lock):
    lock.seek(0)
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as error:
        if error.errno != errno.EACCES:
            raise
        return False
    return True


def main():
    directory = Path(os.environ["LOCALAPPDATA"]) / "SkillToggle"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "app.lock").open("a+b") as lock:
        if not _lock_instance(lock):
            return
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(message)s",
            handlers=[RotatingFileHandler(directory / "skill-toggle.log", maxBytes=250_000, backupCount=1, encoding="utf-8")],
        )
        TrayApp(SkillStore(directory), startup_registration()).run()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        logging.exception("Skill Toggle could not start")
        ctypes.windll.user32.MessageBoxW(None, str(error), APP_NAME, 0x10)
        raise SystemExit(1)
