#!/usr/bin/env python3
"""Выгрузка последних N постов каналов для настройки правил отбора (sample workflow).

  python sample.py                     # habr_ai: 100 постов, остальные: 20
  python sample.py --habr 100 --other 20

Результат: out/sample/<username>.md — последние посты канала (дата, ссылка, текст).
"""
import argparse
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collect import CONFIG, MSK, fetch_telegram

ROOT = Path(__file__).resolve().parent


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--habr", type=int, default=100)
    ap.add_argument("--other", type=int, default=20)
    ap.add_argument("--habr-channel", default="habr_ai")
    ap.add_argument("--out-dir", default="out/sample")
    ap.add_argument("--only", default="", help="список username через запятую: взять только эти каналы")
    ap.add_argument("--limit", type=int, default=0, help="сколько последних постов брать у каналов из --only")
    args = ap.parse_args()

    only = [x.strip() for x in args.only.split(",") if x.strip()]
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=180)
    outdir = ROOT / args.out_dir
    outdir.mkdir(parents=True, exist_ok=True)

    for s in cfg["sources"]:
        u = s["username"]
        if only and u not in only:
            continue
        if only:
            limit = args.limit or args.other
        else:
            limit = args.habr if u == args.habr_channel else args.other
        pages = math.ceil(limit / 20) + 1
        try:
            got = fetch_telegram(u, since, max_pages=pages)
        except Exception as e:
            print(f"FAIL {u}: {e}")
            continue
        got = got[-limit:]
        lines = [f"# {u} — последние {len(got)} постов", ""]
        for p in got:
            d = datetime.fromisoformat(p["date"]).astimezone(MSK).strftime("%Y-%m-%d %H:%M")
            body = (p.get("text") or "").strip() or "_(пост без текста: фото/видео)_"
            lines += [f"### [{d}]({p['url']})", "", body, ""]
        (outdir / f"{u}.md").write_text("\n".join(lines), encoding="utf-8")
        print(f"OK   {u}: {len(got)}")


if __name__ == "__main__":
    main()
