# Builds dist\AbleShare.exe: the companion with Python, iroh and the Remote Script inside. Run from the repo root.
$ErrorActionPreference = "Stop"
python -m pip install -r requirements.txt pyinstaller==6.*
python -m PyInstaller --noconfirm --clean --onefile --windowed --name AbleShare `
    --add-data "remote_script/AbleShare;remote_script/AbleShare" `
    --add-data "assets/icon.png;assets" --add-data "assets/icon-title.png;assets" --icon assets/icon.ico `
    --collect-all iroh `
    packaging/ableshare.py
