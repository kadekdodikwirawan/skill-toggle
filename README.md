# Skill Toggle

Skill Toggle is a Windows tray app for installing and removing local skill packs. It starts with Superpowers configured and switched off.

![Skill Toggle system tray menu and Settings window](screenshots/system-tray-and-setting.png)

| Setting | Default |
| --- | --- |
| Superpowers source | `E:\tools\SKILLS\superpowers\skills` |
| Shared destination | `%USERPROFILE%\.agents\skills` |
| Start with Windows | Off |

## Launch and configure

1. Open a terminal in this folder and run `setup.cmd` with Python 3.13 on `PATH`. Setup installs the dependencies into `.venv` and creates `Skill Toggle.lnk` here.
2. Double-click **Skill Toggle.lnk** in File Explorer to open the app in the tray without a terminal. If the icon is inside the Windows hidden-icons area, open the tray overflow menu.
3. Right-click the tray icon and select **Superpowers** to switch it on or off. Open **Settings** to add packs, change source folders, or choose the shared destination.
4. Check **Start with Windows** to launch at sign-in for your account. If you move the project, run setup again and re-enable the startup setting from the new location.

Switch a pack off before changing its source or removing its configuration. Switch all packs off before changing the shared destination. **Quit** keeps the current installed state.

## How copying works

Each immediate child folder with a `SKILL.md` is a skill. Switching on copies the whole skill folder, including supporting files. A name conflict blocks the entire install. Source changes are picked up the next time you switch the pack off and back on.

Switching off removes the copies recorded by the app. If you edited or replaced an installed folder, the app lists the affected paths and keeps the pack on. Move those folders outside the destination to keep the edits, or restore the original files before trying again.

The app temporarily stages changes next to the shared destination, so Windows needs write access to its parent folder. If recovery is interrupted by a conflicting file, resolve the path shown in the error and choose **Retry Recovery**. Settings and logs are under `%LOCALAPPDATA%\SkillToggle`.

## Tests

Run `.venv\Scripts\python.exe -m unittest discover -s tests -v`. The tests use temporary folders and leave the configured skill directories alone.
