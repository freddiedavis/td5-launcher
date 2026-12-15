#!/usr/bin/env python3
"""Copy src/page.html into launcher.py's PAGE_TEMPLATE. Run after every edit to the page:
launcher.py is the single file that gets deployed, so the page lives inside it. Also refreshes the
online demo's copy of the page (docs/demo/app.html) and its script (from src/demo.js)."""
from pathlib import Path

import demo_build

root = Path(__file__).resolve().parent.parent
target = root / "launcher.py"
s = target.read_text()
page = (root / "src" / "page.html").read_text()
marker = 'PAGE_TEMPLATE = r"""'
start = s.index(marker)
end = s.index('"""', start + len(marker)) + 3
s = s[:start] + marker + page.rstrip("\n") + '\n"""' + s[end:]
target.write_text(s)
print("spliced src/page.html into launcher.py")
demo_build.write_app(root)
print("wrote docs/demo/app.html and docs/demo/demo.js")
