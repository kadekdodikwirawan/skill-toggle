@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1

if not exist ".venv\Scripts\pythonw.exe" (
    python -m venv .venv
    if errorlevel 1 goto failed
)
if not exist ".venv\Scripts\pythonw.exe" goto failed

".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed

powershell.exe -NoProfile -NonInteractive -Command "$ErrorActionPreference = 'Stop'; $project = (Get-Location).Path; $venvPython = Join-Path $project '.venv\Scripts\python.exe'; $base = & $venvPython -c 'import sys; print(sys.base_prefix)'; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; $pythonw = Join-Path $base 'pythonw.exe'; if (!(Test-Path -LiteralPath $pythonw -PathType Leaf)) { throw 'The base Python installation does not include pythonw.exe.' }; & (Join-Path $base 'python.exe') -E -s -c 'from skill_toggle import verify_launch_setup; verify_launch_setup()'; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; $shell = New-Object -ComObject WScript.Shell; $shortcut = $shell.CreateShortcut((Join-Path $project 'Skill Toggle.lnk')); $shortcut.TargetPath = $pythonw; $shortcut.Arguments = ('-E -s ' + [char]34 + (Join-Path $project 'skill_toggle.py') + [char]34); $shortcut.WorkingDirectory = $project; $shortcut.Description = 'Toggle installed skill packs'; $shortcut.Save()"
if errorlevel 1 goto failed

echo Setup complete. Open "Skill Toggle.lnk" to launch the tray app.
popd
exit /b 0

:failed
echo Setup did not finish. Check the error above and run setup.cmd again.
popd
exit /b 1
