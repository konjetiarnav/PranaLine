# Auto-detect Python virtual environment if you use one
$venv = ""
if (Test-Path ".\.venv\Scripts\Activate.ps1") { $venv = ".\.venv\Scripts\Activate.ps1; " }
elseif (Test-Path ".\venv\Scripts\Activate.ps1") { $venv = ".\venv\Scripts\Activate.ps1; " }

# 1. Start FastAPI Backend (excluding .db/.json so live calls don't trigger restarts)
Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd '$PWD\backend'; $venv uvicorn main:app --host 127.0.0.1 --port 8000 --reload --reload-exclude '*.db*' --reload-exclude '*.json'"

# 2. Start LiveKit Voice Agent
Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd '$PWD\agent'; $venv python agent.py dev"

# 3. Start React Frontend
Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd '$PWD\frontend'; npm run dev"

# Wait 3 seconds for servers to boot, then open the dashboard
Start-Sleep -Seconds 3
Start-Process "http://localhost:5173"
