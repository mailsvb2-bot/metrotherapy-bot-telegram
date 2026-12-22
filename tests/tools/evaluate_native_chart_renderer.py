"""Offline evaluation only: capture real existing chart figures on synthetic data.

No production data, no network, no modification of the running chart path.
The comparison uses identical plotted coordinates/ticks/axis bounds and reports
warm render timings. Old and candidate rasterization both encode PNG each time.
"""
from __future__ import annotations

import argparse
import io
import json
import math
import os
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def number(value):
    v = float(value)
    return v if math.isfinite(v) else None


def axis_data(axis):
    lo, hi = axis.get_ylim()
    return {
        "label": axis.get_ylabel(), "min": lo, "max": hi,
        "ticks": [float(x) for x in axis.get_yticks() if lo <= x <= hi],
    }


def extract(fig, size):
    from matplotlib.colors import to_rgb
    from matplotlib.container import BarContainer

    ax = fig.axes[0]
    x_min, x_max = ax.get_xlim()
    spec = {
        "width": size[0], "height": size[1],
        "title": ax.get_title(), "x_label": ax.get_xlabel(),
        "x_context": ax.xaxis.get_offset_text().get_text(),
        "x_min": x_min, "x_max": x_max,
        "x_ticks": [
            {"x": float(x), "label": label.get_text()}
            for x, label in zip(ax.get_xticks(), ax.get_xticklabels(), strict=True)
            if x_min <= x <= x_max
        ],
        "y": axis_data(ax), "secondary_y": axis_data(fig.axes[1]) if len(fig.axes) > 1 else None,
        "series": [], "zero_line": False,
    }
    for i, current in enumerate(fig.axes):
        for line in current.lines:
            if line.get_transform() != current.transData:
                if all(float(y) == 0 for y in line.get_ydata()):
                    spec["zero_line"] = True
                continue
            label = str(line.get_label())
            spec["series"].append({
                "label": "" if label.startswith("_") else label,
                "kind": "line", "secondary": bool(i),
                "color": [round(x*255) for x in to_rgb(line.get_color())],
                "values": [[float(x), number(y)] for x, y in zip(line.get_xdata(orig=False), line.get_ydata(orig=False), strict=True)],
            })
        for container in current.containers:
            if not isinstance(container, BarContainer):
                continue
            label = str(container.get_label())
            if not container.patches:
                continue
            spec["series"].append({
                "label": "" if label.startswith("_") else label,
                "kind": "bar", "secondary": bool(i),
                "bar_width": float(container.patches[0].get_width()),
                "color": [round(x*255) for x in container.patches[0].get_facecolor()[:3]],
                "values": [[float(p.get_x()+p.get_width()/2), float(p.get_height())] for p in container.patches],
            })
    return spec


@contextmanager
def synthetic_read_db(conn):
    yield conn


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--legacy-root", required=True, type=Path,
                        help="Isolated checkout of the old Matplotlib owners (for comparison only)")
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--font", required=True, type=Path)
    parser.add_argument("--font-bold", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--samples", type=int, default=8)
    args = parser.parse_args()
    sys.path.insert(0, str(args.legacy_root.resolve()))
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="metro-chart-eval-") as work:
        os.environ.update(APP_ENV="test", LOAD_DOTENV="0", METRO_DB_ENGINE="sqlite",
                          DATABASE_URL="", METRO_DB_PATH=str(Path(work)/"fixture.db"),
                          MPLCONFIGDIR=str(Path(work)/"mpl"), XDG_CACHE_HOME=str(Path(work)/"cache"), BOT_TOKEN="000000:TEST")
        from PIL import Image
        from matplotlib.figure import Figure
        from services import charts, admin_tariffs
        from services.messenger import progress_charts

        start = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
        rows = [
            {"created": (start+timedelta(days=i,hours=i%5)).isoformat(), "day": (start+timedelta(days=i)).date().isoformat(),
             "pre": None if i%7==3 else (i%13)-6, "post": None if i%6==4 else min(10,(i%13)-2),
             "rating": (i%10)+1}
            for i in range(24)
        ]
        price_events = [{"created": row["created"],"new_price": 100+i*30} for i,row in enumerate(rows[:5])]
        payments_daily = [{"day": row["day"],"cnt": i+1,"amount": (i+1)*100} for i,row in enumerate(rows[:5])]
        conn=sqlite3.connect(":memory:")
        conn.row_factory=sqlite3.Row
        conn.executescript("""
            CREATE TABLE mood_sessions(id INTEGER,user_id INTEGER,day TEXT,slot TEXT,kind TEXT,anchor_id INTEGER,pre_score REAL,post_score REAL,audio_sent INTEGER);
            CREATE TABLE payments(id INTEGER,payload TEXT,created_at TEXT,paid_at TEXT);
            CREATE TABLE plan_price_history(plan_code TEXT,old_price INTEGER,new_price INTEGER,changed_at_utc TEXT);
        """)
        conn.executemany("INSERT INTO mood_sessions VALUES(?,?,?,?,?,?,?,?,?)",[(i+1,1,r["day"],"work","work",i+1,r["pre"],r["post"],1) for i,r in enumerate(rows[:12])])
        conn.executemany("INSERT INTO payments VALUES(?,?,?,?)",[(i,"sub:basic:30",r["created"],r["created"]) for i,r in enumerate(rows[:7])])
        conn.executemany("INSERT INTO plan_price_history VALUES(?,?,?,?)",[("basic",100,i["new_price"],i["created"]) for i in price_events])
        captured=[]
        original=Figure.savefig
        def capture(fig, destination, **kwargs):
            result=original(fig,destination,**kwargs)
            with Image.open(destination) as img:
                size=img.size
                img.verify()
            captured.append((fig,kwargs,size))
            return result
        cases=[
            ("mood",lambda:charts.plot_mood("Работа: динамика состояния",rows)),
            ("overall",lambda:charts.plot_overall(rows[:12],rows[12:])),
            ("state",lambda:charts.plot_state_ratings("Как я прямо сейчас",rows)),
            ("tariff",lambda:charts.plot_tariffs_dynamics("Цены и оплаты",price_events,payments_daily)),
            ("vk_max",lambda:progress_charts.build_vk_mood_progress_chart_path(1).read_bytes()),
            ("admin_tariff",lambda:admin_tariffs.build_tariff_dynamics_images([{"code":"basic","title":"Базовый","price":220}])[0][1]),
        ]
        results=[]
        with patch.object(progress_charts,"DATA_DIR",Path(work)), patch.object(progress_charts,"get_db_ro",lambda:synthetic_read_db(conn)), patch.object(admin_tariffs,"db",lambda:synthetic_read_db(conn)):
            for name, old_path in cases:
                captured.clear()
                with patch.object(Figure,"savefig",capture):
                    old_png=old_path()
                assert len(captured)==1, name
                fig,kwargs,size=captured[0]
                spec=extract(fig,size)
                payload=json.dumps(spec,ensure_ascii=False,allow_nan=False).encode()
                command=[str(args.binary.resolve()),str(args.font.resolve())]
                if args.font_bold:
                    command.append(str(args.font_bold.resolve()))
                def candidate():
                    return subprocess.run(command,input=payload,capture_output=True,check=True,timeout=10).stdout
                new_png=candidate()
                with Image.open(io.BytesIO(new_png)) as image:
                    assert image.size==size, (name,image.size,size)
                    image.verify()
                with Image.open(io.BytesIO(new_png)) as image:
                    assert min(low for low, _high in image.convert("RGB").getextrema()) < 128, name
                (args.output/f"{name}_old.png").write_bytes(old_png)
                (args.output/f"{name}_rust.png").write_bytes(new_png)
                (args.output/f"{name}.json").write_bytes(payload)
                timings={"old":[],"rust":[]}
                for _ in range(args.samples):
                    t=time.perf_counter(); original(fig,io.BytesIO(),**kwargs)
                    timings["old"].append((time.perf_counter()-t)*1000)
                    t=time.perf_counter(); candidate()
                    timings["rust"].append((time.perf_counter()-t)*1000)
                result={"case":name,"size":size,"series":len(spec["series"]),"old_median_ms":round(statistics.median(timings["old"]),2),
                        "rust_median_ms":round(statistics.median(timings["rust"]),2),
                        "old_png_bytes":len(old_png),"rust_png_bytes":len(new_png)}
                results.append(result)
                print(json.dumps(result,ensure_ascii=False),flush=True)
        conn.close()
        (args.output/"results.json").write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding="utf-8")


if __name__=="__main__":
    main()
