# -*- coding: utf-8 -*-
"""Живая проверка основной функции Stihi Parser на реальном stihi.ru.

Запускается вручную перед релизом (не входит в unittest и не ходит в сеть
при `python -m unittest discover -s tests`):

    python tests\\live_smoke.py

Проверяет положительный путь: получение главной страницы, разбор реального
профиля и пагинации `&s=50`, скачивание маленького публичного автора через
`download_poems` (реальный curl, windows-1251, разметка), формат файла и
докачку повторным запуском. Ники, названия и тексты не выводятся; временная
папка удаляется. Реальные капча/403/429/503 намеренно не провоцируются.
"""

from __future__ import annotations

import re
import shutil
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import stihi  # noqa: E402


def check_pagination(fetcher: stihi.Fetcher, candidate_hrefs: list[str]) -> None:
    """Проверяет на реальном профиле, что &s=50 отдаёт новые ссылки."""
    for href in candidate_hrefs[:6]:
        page1_html = fetcher.fetch(stihi.BASE_URL + href)
        page1 = stihi.ProfileParser()
        page1.feed(page1_html)
        if len(page1.poems) < 50:
            continue
        match = re.search(r"/avtor/([^/?#&]+)", href)
        nick = urllib.parse.unquote(match.group(1))
        quoted = urllib.parse.quote(nick, safe="")
        page2_html = fetcher.fetch(f"{stihi.BASE_URL}/avtor/{quoted}&s=50")
        page2 = stihi.ProfileParser()
        page2.feed(page2_html)
        first = [href for href, _ in page1.poems]
        second = [href for href, _ in page2.poems]
        new = [href for href in second if href not in set(first)]
        print(
            "pagination: first=", len(first),
            "second=", len(second),
            "new=", len(new),
        )
        if not second or not new:
            raise AssertionError("second profile page has no new links")
        return
    print("pagination: no 50-link profile among first 6 home-page authors; skipped")


def check_download(fetcher: stihi.Fetcher, candidate_hrefs: list[str]) -> None:
    """Находит маленького автора (1–3 стиха) и качает его во временную папку."""
    chosen: tuple[str, int] | None = None
    for href in candidate_hrefs[:10]:
        html = fetcher.fetch(stihi.BASE_URL + href)
        page = stihi.ProfileParser()
        page.feed(html)
        if 1 <= len(page.poems) <= 3:
            match = re.search(r"/avtor/([^/?#&]+)", href)
            nick = urllib.parse.unquote(match.group(1))
            chosen = (nick, len(page.poems))
            break
    if chosen is None:
        print("download: no author with 1-3 poems among first 10 home-page authors; skipped")
        return
    nick, expected = chosen
    with tempfile.TemporaryDirectory(prefix="stihi-live-") as tmp:
        base = Path(tmp)
        started = time.monotonic()
        summary = stihi.download_poems(nick, base)
        elapsed = round(time.monotonic() - started, 2)
        print(
            "download: status=", summary.status,
            "total=", summary.total,
            "saved=", summary.saved,
            "skipped=", summary.skipped,
            "errors=", len(summary.errors),
            "elapsed=", elapsed, "s",
        )
        if (
            summary.status != "done"
            or summary.total != expected
            or summary.saved != expected
            or summary.skipped != 0
            or summary.errors
        ):
            raise AssertionError(f"unexpected download summary: {summary}")
        files = sorted(summary.folder.glob("*.txt"))
        if len(files) != expected:
            raise AssertionError("unexpected number of saved files")
        for path in files:
            raw = path.read_bytes()
            if b"\r\n" not in raw or b"\n" in raw.replace(b"\r\n", b""):
                raise AssertionError("file line endings are not CRLF")
            data = raw.decode("utf-8")
            if "Ссылка: https://stihi.ru/" not in data:
                raise AssertionError("missing source link in saved file")
        if len(stihi.find_existing_ids(summary.folder)) != expected:
            raise AssertionError("saved IDs are not recognized")
        started = time.monotonic()
        again = stihi.download_poems(nick, base)
        elapsed = round(time.monotonic() - started, 2)
        print(
            "resume: status=", again.status,
            "saved=", again.saved,
            "skipped=", again.skipped,
            "errors=", len(again.errors),
            "elapsed=", elapsed, "s",
        )
        if (
            again.status != "done"
            or again.saved != 0
            or again.skipped != expected
            or again.errors
        ):
            raise AssertionError(f"unexpected resume summary: {again}")


def main() -> int:
    fetcher = stihi.Fetcher()
    started = time.monotonic()
    homepage = fetcher.fetch(stihi.BASE_URL + "/")
    print(
        "homepage: ok",
        len(homepage),
        "chars",
        round(time.monotonic() - started, 2),
        "s",
    )
    hrefs: list[str] = []
    for href in re.findall(r'href="(/avtor/[^"]+)"', homepage):
        if href not in hrefs:
            hrefs.append(href)
    if not hrefs:
        raise AssertionError("no author links on home page")
    check_pagination(fetcher, hrefs)
    check_download(fetcher, hrefs)
    print("LIVE SMOKE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
