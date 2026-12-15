# Gera dist\VoicePTT.exe (um único arquivo, sem console)
# Requisitos: pip install -r requirements.txt pyinstaller
python -m PyInstaller --noconfirm --clean --onefile --windowed --name VoicePTT `
    --icon icon.ico `
    --add-data "icon.ico;." `
    --add-data "silero_vad.onnx;." `
    --collect-data customtkinter `
    --collect-binaries onnxruntime `
    voice_ptt.py
