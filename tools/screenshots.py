"""README screenshots: drive the app on the demo files and render each screen to PNG
with headless Chrome.

    uv run python tools/make_demo_data.py 10000000 demo
    uv run python tools/screenshots.py demo assets
"""

import asyncio
import os
import shutil
import subprocess
import sys

from ddiff.app import DiffApp
from ddiff.grid import Grid

SIZE = (150, 42)


async def wait(app, pilot):
    await pilot.pause(0.05)
    while app.busy or app.view is None or app.diff.stats is None:
        await pilot.pause(0.05)
    await pilot.pause(0.2)


async def shoot(demo: str, out: str) -> list[str]:
    shots = []

    def save(app, name):
        path = os.path.join(out, f"{name}.svg")
        app.save_screenshot(path)
        shots.append(path)

    app = DiffApp(os.path.join(demo, "old.parquet"), os.path.join(demo, "new.parquet"))
    async with app.run_test(size=SIZE) as pilot:
        await wait(app, pilot)
        save(app, "summary")
        await pilot.press("3")
        g = app.query_one("#rows", Grid)
        g.move_to(col=[c.name for c in g.source.columns].index("price"))
        await pilot.press("d")
        await wait(app, pilot)
        g.move_to(row=12)
        await pilot.pause(0.2)
        save(app, "rows")
        await pilot.press("c")
        await pilot.pause(0.5)
        while app.screen.query_one("#body").loading:
            await pilot.pause(0.05)
        save(app, "column")
        await pilot.press("escape", "2")
        await pilot.pause(0.3)
        save(app, "columns")
    return shots


def main():
    demo, out = sys.argv[1], sys.argv[2]
    os.makedirs(out, exist_ok=True)
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    for svg in asyncio.run(shoot(demo, out)):
        png = svg[:-4] + ".png"
        subprocess.run(
            [
                chrome,
                "--headless=new",
                "--disable-gpu",
                "--hide-scrollbars",
                f"--screenshot={png}",
                "--window-size=1780,1060",
                f"file://{os.path.abspath(svg)}",
            ],
            check=True,
            stderr=subprocess.DEVNULL,
        )
        os.remove(svg)
        print(png)


if __name__ == "__main__":
    main()
