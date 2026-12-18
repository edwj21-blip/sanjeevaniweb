@echo off
cd /d "%~dp0"
title SANJEEVANI - Run Tests
echo Running SANJEEVANI Django check and test suite...
if exist "venv\Scripts\activate.bat" (
    call "venv\Scripts\activate.bat"
)
python manage.py check
if errorlevel 1 exit /b 1
python manage.py makemigrations --check --dry-run
if errorlevel 1 exit /b 1
python manage.py test core -v 2
pause
