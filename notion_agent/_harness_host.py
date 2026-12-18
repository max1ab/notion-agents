"""One trusted decision per process. This is not a security sandbox."""
import json
import sys
from pathlib import Path


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from notion_agent.harness import _decide

    code, event = json.load(sys.stdin)
    exec(compile(code, "<harness>", "exec"), {"__name__": "project_harness"})
    print(json.dumps(_decide(event), allow_nan=False))
