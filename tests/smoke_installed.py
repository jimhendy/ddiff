"""Run by CI with the Python of the `uv tool install`ed package: the installed
`ddiff` command must compare two files end to end. Needs nothing but the stdlib."""

import json
import os
import shutil
import subprocess
import sys
import tempfile

ddiff = shutil.which("ddiff")
assert ddiff, "ddiff isn't on PATH"
with tempfile.TemporaryDirectory() as d:
    old, new = os.path.join(d, "old.csv"), os.path.join(d, "new.csv")
    with open(old, "w") as f:
        f.write("id,name,price\n1,a,1.5\n2,b,2.5\n3,c,3.5\n")
    with open(new, "w") as f:
        f.write("id,name,price\n1,a,1.5\n2,B,2.5\n4,d,4.5\n")
    out = subprocess.run([ddiff, old, new, "--json"], capture_output=True, text=True)
    assert out.returncode == 1, (out.returncode, out.stderr)
    result = json.loads(out.stdout)
    assert result["match"]["keys"] == ["id"], result["match"]
    assert result["rows"] == {"removed": 1, "added": 1, "changed": 1, "same": 1}, result["rows"]
    same = subprocess.run([ddiff, old, old, "--summary"], capture_output=True, text=True)
    assert same.returncode == 0, same.stderr
    saved = os.path.join(d, "diff.parquet")
    subprocess.run([ddiff, old, new, "-o", saved], capture_output=True, check=False)
    assert os.path.getsize(saved) > 0
# the TUI imports cleanly
subprocess.run([sys.executable, "-c", "import ddiff.app, ddiff.grid, ddiff.screens"], check=True)
print("smoke test passed")
