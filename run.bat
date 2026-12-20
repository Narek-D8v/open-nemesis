@echo off
REM ============================================================
REM  Nemesis (Nemyusya) launcher for the source repository
REM ============================================================
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHON_VERSION=3.13.18
set PYTHON_URL=https://www.python.org/ftp/python/%PYTHON_VERSION%/python-%PYTHON_VERSION%-amd64.exe

if exist "venv\Scripts\python.exe" goto deps

REM --- Find Python 3.13 or offer to install it ---
set PY_CMD=
py -3.13 --version >nul 2>&1
if not errorlevel 1 set PY_CMD=py -3.13
if defined PY_CMD goto make_venv
python --version 2>nul | findstr /R /C:"Python 3\.13\." >nul
if not errorlevel 1 set PY_CMD=python
if defined PY_CMD goto make_venv

echo.
echo [!] Python 3.13 was not found on this computer.
echo [i] Nemesis needs Python 3.13 to run from the repository.
echo [i] The installer will add Python to PATH and enable long file paths.
set "ANS="
set /p "ANS=Install Python 3.13 now? [Y/N]: "
if /I not "%ANS%"=="Y" goto no_python
goto install_python

:install_python
set "INSTALLER=%TEMP%\nemus-python-%PYTHON_VERSION%-amd64.exe"
echo [*] Downloading Python %PYTHON_VERSION%...
where curl >nul 2>&1
if not errorlevel 1 (
    curl -fL --retry 3 -o "%INSTALLER%" "%PYTHON_URL%"
) else (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Invoke-WebRequest -Uri '%PYTHON_URL%' -OutFile '%INSTALLER%'"
)
if errorlevel 1 goto download_error
if not exist "%INSTALLER%" goto download_error

echo [*] Installing Python %PYTHON_VERSION% (this may take a minute)...
"%INSTALLER%" /quiet InstallAllUsers=0 PrependPath=1 Include_pip=1 Include_launcher=1 Include_test=0 Shortcuts=0
if errorlevel 1 goto install_error
del "%INSTALLER%" >nul 2>&1

REM --- Enable Win32 long paths (needs administrator rights once) ---
reg query "HKLM\SYSTEM\CurrentControlSet\Control\FileSystem" /v LongPathsEnabled 2>nul | find "0x1" >nul
if not errorlevel 1 goto long_paths_done
echo [*] Enabling long file paths (Windows may ask for administrator permission)...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process reg -Verb RunAs -Wait -ArgumentList 'add','HKLM\SYSTEM\CurrentControlSet\Control\FileSystem','/v','LongPathsEnabled','/t','REG_DWORD','/d','1','/f'"
:long_paths_done

REM --- Find the fresh install ---
set PY_CMD=
py -3.13 --version >nul 2>&1
if not errorlevel 1 set PY_CMD=py -3.13
if defined PY_CMD goto make_venv
if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" (
    set "PY_CMD=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    goto make_venv
)
goto install_error

:make_venv
echo [*] Creating virtual environment...
%PY_CMD% -m venv venv
if errorlevel 1 goto error
venv\Scripts\python.exe -m pip install --upgrade pip --quiet

:deps
echo [*] Installing dependencies...
venv\Scripts\python.exe -m pip install -r requirements.txt --quiet
if errorlevel 1 goto error

echo [*] Starting Nemesis...
venv\Scripts\python.exe -m nemus %*
if errorlevel 1 goto error
goto end

:no_python
echo.
echo [X] Python 3.13 is required. Install it from https://www.python.org/downloads/ and run run.bat again.
pause
goto end

:download_error
echo.
echo [X] Could not download Python 3.13. Check your internet connection.
echo     Download it manually from https://www.python.org/downloads/ and run run.bat again.
pause
goto end

:install_error
echo.
echo [X] Python 3.13 was not installed correctly. Install it manually from https://www.python.org/downloads/
pause
goto end

:error
echo.
echo [X] Startup failed.
echo Check that Python 3.13 and network are available.
pause

:end
endlocal
