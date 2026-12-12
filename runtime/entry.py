import os
from pathlib import Path
import sys
Path(os.environ['HOME']).mkdir(parents=True,exist_ok=True)
commands={'test':['-m','unittest','discover','-s','tests','-v'],'demo':['scripts/demo.py'],'job':['scripts/job.py']}
if len(sys.argv)<2 or sys.argv[1] not in commands: raise SystemExit('Use test, demo or job')
os.execv(sys.executable,[sys.executable,*commands[sys.argv[1]],*sys.argv[2:]])
