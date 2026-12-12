@echo off
setlocal
if not exist ".venv\Scripts\python.exe" (
  echo Missing .venv. Create it and install requirements-dev.txt first.
  exit /b 1
)
call .venv\Scripts\activate.bat
rem Do not collect incompatible DLLs from unrelated tools on the caller's PATH.
set "PATH=%VIRTUAL_ENV%\Scripts;%SystemRoot%\System32;%SystemRoot%;%SystemRoot%\System32\Wbem"
set "RESOURCE_DATA=--add-data assets;assets --add-data src\petnest\core\codex-pricing.json;petnest\core --add-data pets\sample_pet;pets\sample_pet --add-data pets\keyboard_cat;pets\keyboard_cat"
if exist "effects" set "RESOURCE_DATA=%RESOURCE_DATA% --add-data effects;effects"
if defined PETNEST_FIREBASE_CONFIG if not exist "%PETNEST_FIREBASE_CONFIG%" (
  echo PETNEST_FIREBASE_CONFIG does not point to a readable file.
  exit /b 1
)
if defined PETNEST_FIREBASE_CONFIG set RESOURCE_DATA=%RESOURCE_DATA% --add-data "%PETNEST_FIREBASE_CONFIG%;."
if not defined PETNEST_FIREBASE_CONFIG if exist "google-services.json" set "RESOURCE_DATA=%RESOURCE_DATA% --add-data google-services.json;."
pyinstaller --noconfirm --clean --onedir --windowed --additional-hooks-dir tools/pyinstaller_hooks --name PetNest --icon assets\icons\petnest-app.ico --paths src %RESOURCE_DATA% src\petnest_launcher.py
if errorlevel 1 exit /b 1
pyinstaller --noconfirm --clean --onefile --windowed --name PetNestStartupHost src\petnest_startup_host.py
if errorlevel 1 exit /b 1
pyinstaller --noconfirm --clean --onefile --windowed --name PetNestUpdateHost --paths src src\petnest_updater.py
if errorlevel 1 exit /b 1

set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%LocalAppData%\Programs\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" (
  echo dist\PetNest was generated, but Inno Setup 6 ISCC.exe was not found.
  echo Install Inno Setup and run this script again: https://jrsoftware.org/isinfo.php
  exit /b 1
)
"%ISCC%" installer\PetNest.iss
if errorlevel 1 exit /b 1
for /f "delims=" %%v in ('python -c "import sys; sys.path.insert(0, 'src'); import petnest; print(petnest.__version__)"') do set "VERSION=%%v"
if not defined VERSION exit /b 1
python tools\create_app_update_manifest.py --version %VERSION% --installer "dist\installer\PetNest-Setup-%VERSION%.exe" --output dist\installer\app-update.json --notes-file "docs\release-notes-%VERSION%.txt" --url "https://github.com/hhhhhhxq/PetNest/releases/download/v%VERSION%/PetNest-Setup-%VERSION%.exe"
