#!/usr/bin/env python3
"""
Сборщик постов из публичных Telegram-каналов через веб-превью t.me/s/<username>.
Только стандартная библиотека Python.

  python collect.py                              # обычный запуск (GitHub Actions или ПК)
  python collect.py --overlap 30 --keep-days 4

Результат:
  data/posts.jsonl      все посты за последние N дней (дедупликация по (source, id))
  out/digest_input.md   все сохранённые посты, сгруппированные по источникам,
                        с датами (МСК) — этот файл читает агент digest в OpenCode
"""
import argparse
import html
import json
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config.json"
POSTS = ROOT / "data" / "posts.jsonl"
OUT = ROOT / "out" / "digest_input.md"
REPORT = ROOT / "out" / "collect_report.txt"
MARKER = ROOT / "out" / "collect_marker.txt"

MSK = timezone(timedelta(hours=3))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


# --------------------------------------------------------------------------- utils
def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept-Language": "ru,en;q=0.8",
        "Accept": "text/html,application/xml,*/*;q=0.8",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.geturl(), r.read().decode("utf-8", "replace")


def parse_dt(value):
    """ISO 8601 (Telegram) -> aware datetime в UTC."""
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def link_repl(m):
    """<a href=X>Т</a> -> [Т](X). Хэштег-ссылки (?q=...) и ссылки на сам канал оставляем текстом."""
    href, text = html.unescape(m.group(1)), html.unescape(re.sub("<[^>]+>", "", m.group(2))).strip()
    if href.startswith("?q=") or re.fullmatch(r"https://t\.me/[A-Za-z0-9_]+", href):
        return text
    return f"[{text}]({href})"


def html_to_text(fragment):
    """HTML из поста/анонса -> читаемый текст со ссылками вида [текст](url)."""
    s = fragment
    s = re.sub(r"<tg-emoji[^>]*>(.*?)</tg-emoji>", r"\1", s, flags=re.S)
    s = re.sub(r'<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', link_repl, s, flags=re.S)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</(p|div|blockquote|pre)>", "\n\n", s, flags=re.I)
    s = re.sub(r"<img[^>]*alt=\"([^\"]*)\"[^>]*>", r"\1", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"\[([^\]]*)\]\(\1\)", r"\1", s)  # [https://x](https://x) -> https://x
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def strip_tags(fragment):
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", fragment, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"[ \t]+", " ", s).strip()


# --------------------------------------------------------------------------- Telegram
MSG_ID = re.compile(r'data-post="([^"]+)"')
MSG_TEXT = re.compile(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.S)
MSG_TIME = re.compile(r'<time[^>]*datetime="([^"]+)"')
PREVIEW = re.compile(r'<a class="tgme_widget_message_link_preview"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S)
PREV_TITLE = re.compile(r'link_preview_title[^>]*>(.*?)</div>', re.S)
PREV_DESC = re.compile(r'link_preview_description[^>]*>(.*?)</div>', re.S)
BEFORE = re.compile(r'\?before=(\d+)')


def fetch_telegram(username, since, max_pages=20, pause=1.0):
    """Возвращает список постов канала, новее чем since."""
    posts, seen_pages, before = [], set(), None
    for _ in range(max_pages):
        url = f"https://t.me/s/{username}" + (f"?before={before}" if before else "")
        final, body = http_get(url)
        if "/s/" not in final:
            raise RuntimeError(f"у канала @{username} нет публичного веб-превью (редирект на {final})")
        chunks = body.split('data-post="')[1:]
        page_min = None
        oldest_dt = None
        for chunk in chunks:
            pid = chunk.split('"', 1)[0]
            t = MSG_TIME.search(chunk)
            if not t:
                continue
            dt = parse_dt(t.group(1))
            if not dt:
                continue
            if oldest_dt is None or dt < oldest_dt:
                oldest_dt = dt
            num = int(pid.rsplit("/", 1)[1])
            page_min = num if page_min is None else min(page_min, num)
            if dt >= since and not any(p["id"] == pid for p in posts):
                m = MSG_TEXT.search(chunk)
                text = html_to_text(m.group(1)) if m else ""
                pv = PREVIEW.search(chunk)
                if not re.search(r"[A-Za-zА-Яа-яЁё]", text) and not pv:
                    text = ""  # только эмодзи/картинки без текста и без превью
                item = {"source": username, "id": pid, "date": dt.isoformat(),
                        "url": f"https://t.me/{username}/{num}", "text": text,
                        "preview_url": None, "preview_title": None, "preview_desc": None}
                if pv:
                    item["preview_url"] = html.unescape(pv.group(1))
                    if not text or html.unescape(pv.group(1)) not in text:
                        text = (text + "\n" if text else "") + f"[{pv.group(1)}]({pv.group(1)})"
                        item["text"] = text
                    pt, pd = PREV_TITLE.search(pv.group(2)), PREV_DESC.search(pv.group(2))
                    item["preview_title"] = strip_tags(pt.group(1)) if pt else None
                    item["preview_desc"] = strip_tags(pd.group(1)) if pd else None
                posts.append(item)
        if page_min is None:
            break
        m = BEFORE.search(body)
        older = int(m.group(1)) if m else None
        if older is None or older in seen_pages or (before is not None and older >= before):
            break
        # останавливаемся, если самый старый пост на странице уже старше окна
        if oldest_dt is not None and oldest_dt < since:
            break
        seen_pages.add(older)
        before = older
        time.sleep(pause)
    posts.sort(key=lambda p: p["date"])
    return posts


# --------------------------------------------------------------------------- storage
def load_posts():
    posts = {}
    if POSTS.exists():
        for line in POSTS.read_text(encoding="utf-8").splitlines():
            if line.strip():
                p = json.loads(line)
                posts[(p["source"], p["id"])] = p
    return posts


def save_posts(posts, keep_from):
    POSTS.parent.mkdir(exist_ok=True)
    alive = [p for p in posts.values() if p["date"] >= keep_from.isoformat()]
    alive.sort(key=lambda p: (p["source"], p["date"]))
    POSTS.write_text("\n".join(json.dumps(p, ensure_ascii=False) for p in alive) + "\n", encoding="utf-8")
    return alive


# --------------------------------------------------------------------------- output
def render(posts, sources, keep_days, now, marker=None):
    notes = {s["name"]: s.get("note", "") for s in sources}
    by_src = {}
    for p in posts:
        by_src.setdefault(p["source"], []).append(p)

    lines = [f"# Посты из Telegram-каналов (хранение {keep_days} дн.)", "",
             f"Собрано: {now.astimezone(MSK).strftime('%Y-%m-%d %H:%M')} МСК"]
    if marker is not None:
        lines.append(f"Учтены посты новее прошлой сводки: {marker.strftime('%Y-%m-%d %H:%M')} МСК")
    lines += ["", "## Инструкции по источникам", ""]
    for s in sources:
        note = notes.get(s["name"]) or "сводка по всем постам, рекламу пропускать"
        lines.append(f"- **{s['name']}**: {note}")
    lines.append("")
    for src, items in by_src.items():
        lines += [f"## {src} ({len(items)})", ""]
        for p in items:
            d = datetime.fromisoformat(p["date"]).astimezone(MSK).strftime('%Y-%m-%d %H:%M')
            head = f"**[{p['title']}]({p['url']})**" if p.get("title") else f"[{p['url']}]({p['url']})"
            body = p.get("text") or ""
            if p.get("preview_title") and p["preview_title"] not in body:
                body += f"\n> Превью ссылки: {p['preview_title']}" + (f" — {p['preview_desc']}" if p.get("preview_desc") else "")
            lines += [f"### {d} — {head}", "", body.strip() or "_(пост без текста: фото/видео)_", ""]
    return "\n".join(lines)


# --------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--overlap", type=int, default=30, help="насколько назад искать новые посты при каждом запуске, часов")
    ap.add_argument("--keep-days", type=int, default=4, help="сколько дней хранить сырые посты")
    args = ap.parse_args()

    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=args.overlap)
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    sources = cfg["sources"]

    posts = load_posts()
    report = []
    for s in sources:
        t0 = time.time()
        try:
            if s.get("type") != "tg":
                raise RuntimeError(f"неизвестный тип источника {s.get('type')!r} (поддерживается только 'tg')")
            got = fetch_telegram(s["username"], since)
            new = 0
            for p in got:
                if (p["source"], p["id"]) not in posts:
                    posts[(p["source"], p["id"])] = p
                    new += 1
            report.append(f"OK   {s['name']}: новых {new}, всего в окне {len(got)} ({time.time() - t0:.1f} с)")
        except Exception as e:  # один сломанный источник не должен ронять остальные
            report.append(f"FAIL {s['name']}: {e}")

    alive = save_posts(posts, now - timedelta(days=args.keep_days))
    OUT.parent.mkdir(exist_ok=True)
    # в digest_input попадают только посты новее прошлой сводки (метка last_digest.txt),
    # иначе за 4 дня хранения файл разрастается и не влезает в контекст модели
    marker = None
    last = OUT.parent / "last_digest.txt"
    if last.exists():
        try:
            marker = datetime.strptime(last.read_text(encoding="utf-8").strip(), "%Y-%m-%d %H:%M").replace(tzinfo=MSK)
        except ValueError:
            marker = None
    fresh = [p for p in alive if marker is None or datetime.fromisoformat(p["date"]) > marker]
    OUT.write_text(render(fresh, sources, args.keep_days, now, marker), encoding="utf-8")
    REPORT.write_text(
        f"Сбор: {now.astimezone(MSK).strftime('%Y-%m-%d %H:%M')} МСК\n\n" + "\n".join(report) + "\n",
        encoding="utf-8",
    )
    MARKER.write_text(now.astimezone(MSK).strftime("%Y-%m-%d %H:%M") + "\n", encoding="utf-8")

    print("\n".join(report))
    print(f"Итого в digest_input: {len(fresh)} постов (хранение: {len(alive)}) -> {OUT.relative_to(ROOT)}")
    if any(r.startswith("FAIL") for r in report):
        sys.exit(0 if len(alive) else 1)


if __name__ == "__main__":
    main()
