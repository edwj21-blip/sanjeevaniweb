@echo off
cd /d "%~dp0"
title SANJEEVANI - Blood Donation Network
color 0C

echo.
echo  ==========================================================
echo   SANJEEVANI - BLOOD DONATION NETWORK
echo   Every Drop Matters. Every Life Counts.
echo  ==========================================================
echo.

:: Check Python
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python is not installed or not in PATH.
    echo Please install Python 3.10+ from https://www.python.org
    pause
    exit /b 1
)

:: Activate local venv if present
if exist "venv\Scripts\activate.bat" (
    call "venv\Scripts\activate.bat"
)

echo [1/4] Checking and installing requirements...
python -c "import django, decouple, whitenoise, dj_database_url, PIL" >nul 2>&1
if errorlevel 1 (
    pip install -r requirements.txt --quiet
    if errorlevel 1 (
        echo [ERROR] Failed to install requirements.
        pause
        exit /b 1
    )
) else (
    pip install -r requirements.txt --quiet >nul 2>&1
)

echo [2/4] Running database migrations...
python manage.py migrate
if errorlevel 1 (
    echo [ERROR] Migration failed.
    pause
    exit /b 1
)

echo [3/4] Collecting static files...
python manage.py collectstatic --noinput --clear >nul 2>&1

echo [4/4] Starting Sanjeevani server...
echo.
echo  ============================================
echo   Website:      http://127.0.0.1:8000
echo   Admin Panel:  http://127.0.0.1:8000/admin/
echo   Staff Dash:   http://127.0.0.1:8000/staff/dashboard/
echo   Health Check: http://127.0.0.1:8000/health/
echo   Press Ctrl+C to stop the server
echo  ============================================
echo.
echo  To create admin user:  python manage.py createsuperuser
echo  To load sample data:   python manage.py create_sample_data
echo.
start "" http://127.0.0.1:8000
python manage.py runserver 127.0.0.1:8000

pause
