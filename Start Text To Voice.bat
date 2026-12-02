@echo off
cd /d "%~dp0"
python -c "import edge_tts" 2>nul || python -m pip install edge-tts
start "" pythonw "%~dp0text_to_voice.py"
