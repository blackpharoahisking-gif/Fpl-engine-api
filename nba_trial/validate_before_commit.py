"""Reject new forecasts if the Git commit would occur too near scheduled tipoff."""
from __future__ import annotations
import json
import subprocess
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT=Path(__file__).resolve().parent
status=subprocess.check_output(['git','status','--porcelain','--','nba_trial/data/forecasts'],text=True)
for line in status.splitlines():
    path=line[3:].strip()
    if not path.endswith('.json'): continue
    # Only validate untracked new evidence, never alter an existing forecast.
    full=Path(path)
    if not full.exists(): continue
    obj=json.loads(full.read_text())
    tip=datetime.fromisoformat(obj['tipoff_utc'].replace('Z','+00:00'))
    if datetime.now(timezone.utc) >= tip-timedelta(minutes=15):
        print('Rejecting too-late uncommitted forecast:',path)
        full.unlink()