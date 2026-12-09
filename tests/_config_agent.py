"""A replay agent whose behaviour comes from a config file (path in
$HOTATO_AGENT_CONFIG, or argv[1]): {"mode": "buggy" | "fixed" | "late"}."""

import json
import os
import runpy
import sys

path = sys.argv[1] if len(sys.argv) > 1 else os.environ["HOTATO_AGENT_CONFIG"]
with open(path, encoding="utf-8") as f:
    mode = json.load(f)["mode"]
here = os.path.dirname(os.path.abspath(__file__))
sys.argv = ["agent", "--" + mode]
runpy.run_path(os.path.join(here, "_replay_fake_agent.py"), run_name="__main__")
