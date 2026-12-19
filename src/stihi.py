#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Скачивание всех стихов автора со Стихи.ру в txt-файлы с докачкой."""

from __future__ import annotations

import atexit
import json
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import ssl
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from tkinter.scrolledtext import ScrolledText
except Exception:  # noqa: BLE001 — консольный режим работает и без tkinter
    tk = None
    ttk = None
    filedialog = None
    messagebox = None
    ScrolledText = None

APP_VERSION = "1.1.1"
BASE_URL = "https://stihi.ru"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DELAY = 0.8          # базовая пауза между запросами к сайту, секунд
JITTER = 0.4         # случайная добавка к паузе, секунд
RETRIES = 4          # сколько раз пробовать один адрес
TIMEOUT = 30         # таймаут одного запроса, секунд
MAX_TITLE_LEN = 100  # максимальная длина названия в имени файла
PROGRESS_WIDTH = 20  # ширина полоски прогресса в символах

BLOCK_STATUSES = {403, 429, 503}
BLOCK_PAUSE = 10     # первая пауза при ограничении запросов, секунд

_cookie_file: str | None = None


class HttpError(RuntimeError):
    """Сайт ответил не 200."""

    def __init__(self, code: int) -> None:
        super().__init__(f"сайт ответил HTTP {code}")
        self.code = code


class Cancelled(Exception):
    """Загрузку остановили (кнопка «Остановить» или закрытие окна)."""


class SiteBlockedError(RuntimeError):
    """Сайт показал проверку или ограничил запросы — продолжать нельзя."""


def _get_cookie_file() -> str:
    """Общий файл cookies на время запуска — как одна сессия браузера."""
    global _cookie_file
    if _cookie_file is None:
        fd, path = tempfile.mkstemp(prefix="stihi_cookies_", suffix=".txt")
        os.close(fd)
        _cookie_file = path
        atexit.register(_remove_cookie_file, path)
    return _cookie_file


def _remove_cookie_file(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


# --------------------------------------------------------------------------
# Загрузка страниц
# --------------------------------------------------------------------------

def _stop_requested(stop_event) -> bool:
    return stop_event is not None and stop_event.is_set()


def _kill_process(proc: subprocess.Popen) -> None:
    try:
        proc.kill()
        proc.communicate(timeout=5)
    except Exception:  # noqa: BLE001
        pass


def _remove_temp_file(path: str) -> None:
    """Удаляет временный файл; после убитого curl Windows отпускает его не сразу."""
    for attempt in range(5):
        try:
            os.remove(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if attempt == 4:
                return
            time.sleep(0.05)


def _fetch_curl(url: str, stop_event=None) -> bytes:
    fd, tmp = tempfile.mkstemp(suffix=".html")
    os.close(fd)
    proc: subprocess.Popen | None = None
    try:
        cmd = [
            "curl", "-sS", "-L", "--compressed",
            "--max-time", str(TIMEOUT),
            "-A", USER_AGENT,
            "-H", "Accept-Language: ru-RU,ru;q=0.9,en;q=0.8",
            "-b", _get_cookie_file(),
            "-c", _get_cookie_file(),
            "-o", tmp,
            "-w", "%{http_code}",
            url,
        ]
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            # В оконной программе консольный curl без этого флага Windows
            # запускает в новом консольном окне — оно мелькает на каждом стихе.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        deadline = time.monotonic() + TIMEOUT + 15
        while proc.poll() is None:
            if _stop_requested(stop_event):
                raise Cancelled()
            if time.monotonic() > deadline:
                raise RuntimeError("ошибка сети: превышено время ожидания")
            time.sleep(0.05)
        stdout, stderr = proc.communicate()
        code = (stdout or "").strip()
        if proc.returncode != 0:
            err = (stderr or "").strip() or f"код {proc.returncode}"
            raise RuntimeError(f"ошибка сети: {err}")
        if code != "200":
            try:
                raise HttpError(int(code))
            except ValueError:
                raise RuntimeError(f"сайт ответил HTTP {code}") from None
        with open(tmp, "rb") as fh:
            return fh.read()
    finally:
        # Сюда попадаем и при отмене, и при Ctrl+C — дочерний curl не оставляем.
        if proc is not None and proc.poll() is None:
            _kill_process(proc)
        _remove_temp_file(tmp)


def _fetch_urllib(url: str, stop_event=None) -> bytes:
    if _stop_requested(stop_event):
        raise Cancelled()
    ctx = ssl.create_default_context()
    try:
        import certifi  # необязателен, но помогает с сертификатом сайта
        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx) as resp:
        data = resp.read()
    if _stop_requested(stop_event):
        raise Cancelled()
    return data


class Fetcher:
    """Загрузка страниц с паузами, повторами и отменой.

    Всё состояние (множитель паузы, серии ошибок) — у объекта, поэтому
    каждый запуск загрузки начинает со свежими настройками.
    """

    def __init__(self, fetch_once=None, stop_event=None, notify=None) -> None:
        self.delay_multiplier = 1.0
        self.blocked_streak = 0
        self.network_streak = 0
        self._last_request = 0.0
        self._stop = stop_event
        self._notify = notify
        self._fetch_once = fetch_once if fetch_once is not None else self._fetch_once_real

    def check_stop(self) -> None:
        if _stop_requested(self._stop):
            raise Cancelled()

    def sleep(self, seconds: float) -> None:
        """Пауза, которую можно прервать отменой."""
        self.check_stop()
        if seconds <= 0:
            return
        if self._stop is not None:
            if self._stop.wait(seconds):
                raise Cancelled()
        else:
            time.sleep(seconds)
        self.check_stop()

    def slow_down(self) -> None:
        """После сигнала об ограничении запросов делаем паузы длиннее."""
        self.delay_multiplier = min(4.0, self.delay_multiplier * 1.5)

    def _notice(self, message: str) -> None:
        if self._notify is not None:
            self._notify(message)

    def _fetch_once_real(self, url: str) -> bytes:
        wait = DELAY * self.delay_multiplier + random.uniform(
            0.0, JITTER * self.delay_multiplier
        )
        if self._last_request:
            elapsed = time.monotonic() - self._last_request
            if elapsed < wait:
                self.sleep(wait - elapsed)
        self.check_stop()
        try:
            if shutil.which("curl"):
                return _fetch_curl(url, self._stop)
            return _fetch_urllib(url, self._stop)
        finally:
            self._last_request = time.monotonic()

    def fetch(self, url: str) -> str:
        """Скачивает страницу и возвращает текст в кодировке сайта.

        Если сайт временно ограничил запросы (403/429/503), делает паузу
        подольше и пробует ещё раз, а последующие паузы увеличивает.
        """
        last_error: Exception | None = None
        for attempt in range(1, RETRIES + 1):
            self.check_stop()
            try:
                raw = self._fetch_once(url)
                self.check_stop()
                self.blocked_streak = 0
                self.network_streak = 0
                return raw.decode("windows-1251", errors="replace")
            except Cancelled:
                raise
            except HttpError as exc:
                last_error = exc
                if attempt < RETRIES:
                    if exc.code in BLOCK_STATUSES:
                        self.slow_down()
                        pause = BLOCK_PAUSE * attempt
                        self._notice(
                            f"Сайт ограничил запросы (HTTP {exc.code}). "
                            f"Пауза {pause} с, потом повтор..."
                        )
                        self.sleep(pause)
                    else:
                        # Обычная ошибка сайта — короткая пауза.
                        self.sleep(1.5 * attempt)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                # Обрыв связи — короткие повторы. Долгих пауз здесь нет.
                if attempt < RETRIES:
                    self.sleep(1.5 * attempt)
        if isinstance(last_error, HttpError):
            if last_error.code in BLOCK_STATUSES:
                self.blocked_streak += 1
                raise SiteBlockedError(str(last_error))
            raise RuntimeError(str(last_error))
        self.network_streak += 1
        raise RuntimeError(str(last_error))


CAPTCHA_MARKERS = (
    "captcha",
    "подтвердите, что вы не робот",
    "проверка, что вы не робот",
    "доступ ограничен",
    "слишком много запросов",
)

# Фразы блок-страницы, которые не должны попасть в файл как «стих», даже если
# сайт завернул сообщение в div.text. Голое слово «captcha» здесь не ищем,
# чтобы не принять за блокировку настоящий стих о капче.
BLOCK_TEXT_MARKERS = (
    "подтвердите, что вы не робот",
    "проверка, что вы не робот",
    "доступ ограничен",
    "слишком много запросов",
    "введите код с картинки",
    "введите символы с картинки",
    "вы не робот",
)

BLOCKED_MESSAGE_TEXT = (
    "сайт показал проверку или ограничил доступ — подождите и запустите снова"
)


class _OutsideTextExtractor(HTMLParser):
    """HTML страницы без содержимого div.text и без текста заголовков h1/title.

    Текст стиха лежит в div.text, а название — в h1; их содержимое проверяется
    отдельно (`check_not_blocked_text`), чтобы стих с названием «Captcha» не
    принимался за блок-страницу. Теги/атрибуты, формы и скрипты вне стиха
    остаются — по ним ловятся страницы проверки.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.depth = 0
        self.skip_data = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        raw = self.get_starttag_text() or ""
        if tag in ("h1", "title"):
            self.skip_data += 1
        if tag == "div":
            if self.depth > 0:
                self.depth += 1
            else:
                data = dict(attrs)
                classes = (data.get("class") or "").split()
                if "text" in classes:
                    self.depth = 1
        if self.depth == 0:
            self.parts.append(raw)

    def handle_startendtag(self, tag: str, attrs) -> None:
        if self.depth == 0:
            self.parts.append(self.get_starttag_text() or f"<{tag}/>")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("h1", "title") and self.skip_data > 0:
            self.skip_data -= 1
        if tag == "div" and self.depth > 0:
            self.depth -= 1
            return
        if self.depth == 0:
            self.parts.append(f"</{tag}>")

    def _collect(self, text: str) -> None:
        if self.depth == 0 and self.skip_data == 0:
            self.parts.append(text)

    def handle_data(self, data: str) -> None:
        self._collect(data)

    def handle_entityref(self, name: str) -> None:
        self._collect(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._collect(f"&#{name};")


def html_outside_text(html: str) -> str:
    """Разметка страницы без текста стиха — для поиска признаков блокировки."""
    parser = _OutsideTextExtractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001
        return html
    return "".join(parser.parts)


def check_not_blocked_page(html: str) -> None:
    """Если вместо страницы показана проверка/ограничение — понятная ошибка."""
    low = html.lower()
    if any(marker in low for marker in CAPTCHA_MARKERS):
        raise SiteBlockedError(BLOCKED_MESSAGE_TEXT)


def check_not_blocked_text(title: str, text: str) -> None:
    """Проверяет сам заголовок и текст стиха на фразы блок-страницы."""
    combined = f"{title}\n{text}".lower()
    if any(marker in combined for marker in BLOCK_TEXT_MARKERS):
        raise SiteBlockedError(BLOCKED_MESSAGE_TEXT)
    # Совсем короткий «стих» из одного слова captcha/капча — это заглушка
    # проверки, а не стихотворение.
    only = re.sub(r"[\W_]+", "", text.lower())
    if only in ("captcha", "капча"):
        raise SiteBlockedError(BLOCKED_MESSAGE_TEXT)


def check_not_blocked_full_page(html: str) -> None:
    """Полная проверка страницы, где нет текста стиха/списка (пустой профиль
    или пустой div.text): все фразы блок-страниц и голая «капча»."""
    low = html.lower()
    if any(marker in low for marker in CAPTCHA_MARKERS):
        raise SiteBlockedError(BLOCKED_MESSAGE_TEXT)
    if any(marker in low for marker in BLOCK_TEXT_MARKERS):
        raise SiteBlockedError(BLOCKED_MESSAGE_TEXT)
    if "капча" in low:
        raise SiteBlockedError(BLOCKED_MESSAGE_TEXT)


# --------------------------------------------------------------------------
# Разбор страниц
# --------------------------------------------------------------------------

class ProfileParser(HTMLParser):
    """Достаёт имя автора и список ссылок на стихи со страницы профиля."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.author_parts: list[str] = []
        self.poems: list[tuple[str, str]] = []
        self._in_h1 = False
        self._in_poem = False
        self._poem_href = ""
        self._poem_title: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "h1":
            self._in_h1 = True
        elif tag == "a":
            data = dict(attrs)
            classes = (data.get("class") or "").split()
            href = data.get("href") or ""
            if "poemlink" in classes and re.match(r"^/\d{4}/\d{2}/\d{2}/\d+$", href):
                self._in_poem = True
                self._poem_href = href
                self._poem_title = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "h1":
            self._in_h1 = False
        elif tag == "a" and self._in_poem:
            self._in_poem = False
            title = re.sub(r"\s+", " ", "".join(self._poem_title)).strip()
            self.poems.append((self._poem_href, title))

    def handle_data(self, data: str) -> None:
        if self._in_h1:
            self.author_parts.append(data)
        if self._in_poem:
            self._poem_title.append(data)

    @property
    def author(self) -> str:
        return re.sub(r"\s+", " ", "".join(self.author_parts)).strip()


class PoemParser(HTMLParser):
    """Достаёт название и текст стихотворения со страницы стиха."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self._in_h1 = False
        self._text_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "h1":
            self._in_h1 = True
        elif tag == "div":
            if self._text_depth > 0:
                self._text_depth += 1
            else:
                data = dict(attrs)
                classes = (data.get("class") or "").split()
                if "text" in classes:
                    self._text_depth = 1
        elif tag == "br" and self._text_depth > 0:
            self.text_parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag == "h1":
            self._in_h1 = False
        elif tag == "div" and self._text_depth > 0:
            self._text_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._in_h1:
            self.title_parts.append(data)
        if self._text_depth > 0:
            # Переводы строк в исходном HTML — это просто форматирование кода
            # страницы; строки стиха разделяются тегами <br>. Убираем их,
            # а значимый текст сохраняем как есть.
            clean = data.replace("\r", "").replace("\n", "")
            if clean.strip():
                self.text_parts.append(clean)

    @property
    def title(self) -> str:
        return "".join(self.title_parts).strip()

    @property
    def text(self) -> str:
        text = "".join(self.text_parts)
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
        lines = [line.rstrip() for line in text.split("\n")]
        return "\n".join(lines).strip("\n")


# --------------------------------------------------------------------------
# Имена, ссылки, файлы
# --------------------------------------------------------------------------

def parse_author_input(value: str) -> str:
    """Возвращает ник автора из ника или ссылки на профиль Стихи.ру."""
    raw = value.strip()
    if not raw:
        return ""
    # Ссылка только на Стихи.ру (или относительный путь /avtor/<ник>);
    # чужие сайты с тем же путём не принимаем.
    is_link = (
        "://" in raw
        or raw.startswith("//")
        or re.match(r"^(?:www\.)?stihi\.ru(?:[/:?#]|$)", raw, re.I) is not None
        or re.match(r"^[^/\s]+\.[^/\s]+/", raw) is not None
    )
    if is_link:
        if "://" in raw:
            candidate = raw
        elif raw.startswith("//"):
            candidate = "https:" + raw
        else:
            candidate = "https://" + raw
        try:
            parsed = urllib.parse.urlsplit(candidate)
            host = (parsed.hostname or "").lower()
        except ValueError:
            return ""
        if host not in ("stihi.ru", "www.stihi.ru"):
            return ""
        match = re.search(r"/avtor/([^/?#&]+)", parsed.path)
        if match:
            return urllib.parse.unquote(match.group(1)).strip()
        return ""
    if raw.startswith("/avtor/"):
        match = re.search(r"/avtor/([^/?#&]+)", raw)
        if match:
            return urllib.parse.unquote(match.group(1)).strip()
        return ""
    nick = raw.strip("/").strip()
    if "/" in nick or "\\" in nick:
        return ""
    return nick


def make_poem_id(href: str) -> str:
    """Уникальный цифровой идентификатор стиха из ссылки /ГГГГ/ММ/ДД/номер."""
    numbers = re.findall(r"\d+", href)
    if len(numbers) >= 4:
        return "".join(numbers[:4])
    return "".join(numbers) or re.sub(r"\D+", "", href) or "0"


def clean_title(raw: str) -> str:
    title = re.sub(r"\s+", " ", raw.replace("\xa0", " ")).strip()
    if not title:
        return ""
    # На Стихи.ру «***» — это фактически стих без названия.
    if re.fullmatch(r"\*+(?:\s*\*+)*", title):
        return ""
    return title


def sanitize_filename(title: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title)
    name = re.sub(r"\s+", " ", name).strip(" .")
    # Зарезервированные имена Windows — и с расширением (CON.txt, NUL.log).
    stem = name.split(".", 1)[0].rstrip(" ")
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])", stem):
        name = "_" + name
    if len(name) > MAX_TITLE_LEN:
        name = name[:MAX_TITLE_LEN].rstrip(" .")
    return name


def date_from_pid(pid: str) -> str:
    if len(pid) >= 8 and pid[:8].isdigit():
        return f"{pid[:4]}-{pid[4:6]}-{pid[6:8]}"
    return pid


def make_filename(pid: str, title: str, folder: Path | None = None) -> str:
    safe = sanitize_filename(clean_title(title))
    if safe:
        return f"{safe} ({pid}).txt"
    base = date_from_pid(pid)
    if folder is None:
        return f"{base}.txt"
    name = f"{base}.txt"
    if not (folder / name).exists():
        return name
    number = 2
    while (folder / f"{base} ({number}).txt").exists():
        number += 1
    return f"{base} ({number}).txt"


LINK_ID_RE = re.compile(
    r"Ссылка:\s*https?://stihi\.ru/(\d{4})/(\d{2})/(\d{2})/(\d+)"
)


def id_from_file(path: Path) -> str:
    """ID стиха из строки «Ссылка:» внутри уже скачанного файла."""
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            head = fh.read(1024)
    except OSError:
        return ""
    match = LINK_ID_RE.search(head)
    if match:
        return "".join(match.groups())
    return ""


def id_from_filename(name: str) -> str:
    match = re.match(r"^.* \((\d{8,})\)\.txt$", name)
    if match:
        return match.group(1)
    match = re.match(r"^(\d{8,})\.txt$", name)
    if match:
        return match.group(1)
    return ""


def find_existing_ids(folder: Path) -> set[str]:
    """Собирает ID уже скачанных стихов по ссылкам и именам файлов."""
    found: set[str] = set()
    if not folder.is_dir():
        return found
    for item in folder.iterdir():
        if not item.is_file() or item.suffix.lower() != ".txt":
            continue
        try:
            if item.stat().st_size == 0:
                continue
        except OSError:
            continue
        pid = id_from_file(item) or id_from_filename(item.name)
        if pid:
            found.add(pid)
    return found


def save_poem(folder: Path, pid: str, title: str, text: str, url: str) -> Path:
    title = clean_title(title)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / make_filename(pid, title, folder)
    header = []
    if title:
        header.append(title)
    header.append(f"Ссылка: {url}")
    body = "\n".join(header) + "\n\n" + text.strip() + "\n"
    part = folder / (target.name + ".part")
    try:
        with open(part, "w", encoding="utf-8", newline="\r\n") as fh:
            fh.write(body)
        os.replace(part, target)
    finally:
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass
    return target


# --------------------------------------------------------------------------
# Основной сценарий
# --------------------------------------------------------------------------

def load_poem_list(nick: str, fetcher: Fetcher) -> tuple[str, list[tuple[str, str]]]:
    quoted = urllib.parse.quote(nick, safe="")
    url = f"{BASE_URL}/avtor/{quoted}"
    first_html = fetcher.fetch(url)
    page = ProfileParser()
    page.feed(first_html)
    if not page.poems:
        check_not_blocked_full_page(first_html)
    author = page.author or nick
    poems: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(entries: list[tuple[str, str]]) -> int:
        added = 0
        for href, title in entries:
            if href not in seen:
                seen.add(href)
                poems.append((href, title))
                added += 1
        return added

    entries = page.poems
    add(entries)
    start = 50
    while len(entries) >= 50 and start <= 20000:
        fetcher.check_stop()
        url = f"{BASE_URL}/avtor/{quoted}&s={start}"
        html = fetcher.fetch(url)
        page = ProfileParser()
        page.feed(html)
        entries = page.poems
        if not entries:
            check_not_blocked_full_page(html)
            break
        if add(entries) == 0:
            break
        start += 50
    return author, poems


def script_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


@dataclass
class DownloadSummary:
    """Итог одного запуска загрузки."""

    status: str = "done"  # done | errors | blocked | network | cancelled | empty
    author: str = ""
    folder: Path | None = None
    total: int = 0
    saved: int = 0
    skipped: int = 0
    existing_before: int = 0
    errors: list[tuple[str, str, str]] = field(default_factory=list)
    message: str = ""
    missing: list[tuple[str, str, str]] = field(default_factory=list)
    errors_file: Path | None = None  # куда записан автосписок нескачанных
    auto_save_failed: bool = False  # не удалось записать/удалить автосписок


BLOCKED_MESSAGE = (
    "Сайт ограничил запросы или показал проверку. Загрузка остановлена, "
    "чтобы не усугублять. Подождите несколько минут и запустите снова — "
    "уже скачанное останется, недостающее докачается."
)
NETWORK_MESSAGE = (
    "Несколько стихов подряд не скачались из-за связи. Проверьте интернет "
    "и запустите загрузку снова — уже скачанное останется, недостающее "
    "докачается."
)
CANCELLED_MESSAGE = (
    "Загрузка остановлена. Уже скачанное осталось на месте; при следующем "
    "запуске недостающее докачается."
)
AUTO_FILE_WARNING = (
    "Не удалось обновить файл нескачанных рядом с папкой "
    "(возможно, он открыт в другой программе)."
)


@dataclass
class ResultView:
    """Готовый текст итога для окна (без привязки к Tk — удобно тестировать)."""

    status_text: str
    status_kind: str  # normal | ok | error
    log_lines: list[str] = field(default_factory=list)


def describe_summary(summary: DownloadSummary) -> ResultView:
    saved_skipped = (
        f"сохранено {summary.saved}, уже было {summary.skipped}, "
        f"ошибок {len(summary.errors)}"
    )
    file_lines: list[str] = []
    if summary.errors_file is not None:
        file_lines.append(f"Список нескачанных сохранён: {summary.errors_file}")
    if summary.auto_save_failed:
        file_lines.append(AUTO_FILE_WARNING)

    if summary.status == "empty":
        return ResultView(summary.message, "error", [summary.message])
    if summary.status == "cancelled":
        return ResultView(
            "Загрузка остановлена.",
            "normal",
            ["", summary.message, *file_lines],
        )
    if summary.status in ("blocked", "network"):
        return ResultView(
            summary.message,
            "error",
            [
                "",
                f"Остановлено: {saved_skipped}.",
                summary.message,
                *file_lines,
            ],
        )
    if summary.status == "errors":
        return ResultView(
            f"Готово с ошибками: {saved_skipped}.",
            "error",
            ["", f"Готово: {saved_skipped}.", summary.message, *file_lines],
        )
    return ResultView(
        f"Готово: {saved_skipped}.",
        "ok",
        ["", f"Готово: {saved_skipped}.", *file_lines],
    )


def safe_folder_name(nick: str) -> str:
    safe_nick = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", nick).strip(" .") or "author"
    return f"poems {safe_nick}"


def download_poems(
    nick: str,
    base_dir: Path,
    fetch_once=None,
    stop_event=None,
    on_event=None,
) -> DownloadSummary:
    """Скачивает стихи автора в base_dir/poems <ник> с докачкой.

    on_event(event, data) получает события:
      info  {message}
      notice {message} — пауза из-за ограничения запросов
      list  {author, total, folder, existing}
      poem  {index, total, label, status, error, url}
    Отмена — через stop_event (threading.Event). Возвращает итог запуска.
    """

    def emit(event: str, payload: dict) -> None:
        if on_event is not None:
            on_event(event, dict(payload))

    fetcher = Fetcher(
        fetch_once=fetch_once,
        stop_event=stop_event,
        notify=lambda message: emit("notice", {"message": message}),
    )

    emit("info", {"message": "Загружаю список стихов..."})
    author, poems = load_poem_list(nick, fetcher)
    if not poems:
        return DownloadSummary(
            status="empty",
            author=author,
            message="На странице автора не найдено ни одного стихотворения.",
        )

    folder = Path(base_dir) / safe_folder_name(nick)
    existing = find_existing_ids(folder)
    summary = DownloadSummary(
        author=author,
        folder=folder,
        total=len(poems),
        existing_before=len(existing),
    )
    emit(
        "list",
        {
            "author": author,
            "total": len(poems),
            "folder": folder,
            "existing": len(existing),
        },
    )

    total = len(poems)
    status = "done"

    def poem_event(index, label, state, error, url) -> None:
        emit(
            "poem",
            {
                "index": index,
                "total": total,
                "label": label,
                "status": state,
                "error": error,
                "url": url,
            },
        )

    try:
        for index, (href, list_title) in enumerate(poems, 1):
            fetcher.check_stop()
            url = BASE_URL + href
            pid = make_poem_id(href)
            label = clean_title(list_title) or date_from_pid(pid)

            if pid in existing:
                summary.skipped += 1
                poem_event(index, label, "skipped", None, url)
                continue

            try:
                html = fetcher.fetch(url)
                page = PoemParser()
                page.feed(html)
                title = clean_title(page.title) or clean_title(list_title)
                text = page.text
                if not text.strip():
                    check_not_blocked_full_page(html)
                    raise RuntimeError("не найден текст стихотворения")
                # Сначала признаки проверки в разметке вне самого стиха,
                # затем — в заголовке и тексте (блок-страница в div.text).
                check_not_blocked_page(html_outside_text(html))
                check_not_blocked_text(title or clean_title(list_title), text)
                save_poem(folder, pid, title, text, url)
                existing.add(pid)
                summary.saved += 1
                poem_event(index, title or date_from_pid(pid), "saved", None, url)
            except Cancelled:
                raise
            except SiteBlockedError as exc:
                summary.errors.append((label, url, str(exc)))
                poem_event(index, label, "error", str(exc), url)
                status = "blocked"
                summary.message = BLOCKED_MESSAGE
                break
            except Exception as exc:  # noqa: BLE001
                summary.errors.append((label, url, str(exc)))
                poem_event(index, label, "error", str(exc), url)
                if fetcher.network_streak >= 3:
                    status = "network"
                    summary.message = NETWORK_MESSAGE
                    break
    except Cancelled:
        status = "cancelled"
        summary.message = CANCELLED_MESSAGE

    if status == "done" and summary.errors:
        status = "errors"
        summary.message = (
            "Часть стихов не скачалась. Запустите загрузку ещё раз — "
            "недостающее докачается."
        )
    elif status == "done":
        summary.message = "Готово."
    summary.status = status

    # Автосписок нескачанных — здесь, а не в окне: работает и в консоли,
    # и при закрытии окна, и покрывается автотестами.
    error_map = {url: err for _label, url, err in summary.errors}
    missing: list[tuple[str, str, str]] = []
    if status in ("blocked", "network") or (
        status == "cancelled" and summary.errors
    ):
        for href, list_title in poems:
            pid = make_poem_id(href)
            if pid in existing:
                continue
            url = BASE_URL + href
            label = clean_title(list_title) or date_from_pid(pid)
            missing.append((label, url, error_map.get(url, "загрузка остановлена")))
    elif status == "errors":
        missing = list(summary.errors)

    summary.missing = missing
    if status == "done" and not summary.errors:
        if not remove_errors_list(folder):
            summary.auto_save_failed = True
    elif missing:
        saved_to = save_errors_list(folder, summary.author, missing)
        summary.errors_file = saved_to
        summary.auto_save_failed = saved_to is None
    return summary


def format_progress(done: int, total: int) -> str:
    """Строка прогресса: номер, процент и полоска."""
    width = max(2, len(str(total)))
    percent = int(done * 100 / total) if total else 100
    filled = int(round(PROGRESS_WIDTH * done / total)) if total else PROGRESS_WIDTH
    bar = "#" * filled + "-" * (PROGRESS_WIDTH - filled)
    return f"[{done:>{width}}/{total}] {percent:>3}% [{bar}]"


def _console_events(event: str, data: dict) -> None:
    if event == "info":
        print(data["message"])
    elif event == "notice":
        print()
        print(f"  {data['message']}")
    elif event == "list":
        print()
        print(f"Автор: {data['author']}")
        print(f"Найдено стихов: {data['total']}")
        print(f"Папка: {data['folder']}")
        print(f"Уже скачано: {data['existing']}")
        print()
    elif event == "poem":
        line = format_progress(data["index"], data["total"])
        if data["status"] == "saved":
            state = "сохранено"
        elif data["status"] == "skipped":
            state = "уже есть"
        else:
            state = f"ОШИБКА: {data['error']}"
        print(f"{line} {data['label']} — {state}")


def console_main() -> int:
    print("Скачивание стихов автора со Стихи.ру")
    print()
    try:
        raw = input("Введите ник автора или ссылку на страницу автора:\n> ")
    except (EOFError, KeyboardInterrupt):
        print()
        return 0

    nick = parse_author_input(raw)
    if not nick:
        print("Не получилось понять ник или ссылку. Пример: nickname")
        print("или https://stihi.ru/avtor/nickname")
        return 1

    try:
        summary = download_poems(nick, script_dir(), on_event=_console_events)
    except KeyboardInterrupt:
        print("\nПрервано. Запустите скрипт снова — недостающие стихи докачаются.")
        return 130
    except Cancelled:
        print("\nПрервано. Запустите скрипт снова — недостающие стихи докачаются.")
        return 130
    except Exception as exc:  # noqa: BLE001
        print(f"Не удалось загрузить страницу автора: {exc}")
        return 1

    if summary.status == "empty":
        print(summary.message)
        return 1

    print()
    if summary.status == "cancelled":
        print(summary.message)
        if summary.errors_file is not None:
            print(f"Список нескачанных сохранён: {summary.errors_file}")
        if summary.auto_save_failed:
            print(AUTO_FILE_WARNING)
        return 130
    if summary.status in ("done", "errors"):
        print(
            f"Готово: сохранено {summary.saved}, уже было {summary.skipped}, "
            f"ошибок {len(summary.errors)}."
        )
    else:
        print(
            f"Остановлено: сохранено {summary.saved}, уже было {summary.skipped}, "
            f"ошибок {len(summary.errors)}."
        )
    if summary.errors:
        print("Не скачались:")
        for label, url, err in summary.errors:
            print(f"  {label} — {url} — {err}")
    if summary.errors_file is not None:
        print(f"Список нескачанных сохранён: {summary.errors_file}")
    if summary.auto_save_failed:
        print(AUTO_FILE_WARNING)
    if summary.status == "done":
        return 0
    if summary.status == "errors":
        print("Запустите скрипт ещё раз — он докачает только недостающие стихи.")
        return 1
    print()
    print(summary.message)
    return 1


def pause_before_close() -> None:
    """В интерактивном окне не закрывать консоль сразу — видно итог."""
    try:
        if not sys.stdin.isatty():
            return
    except Exception:
        return
    try:
        input("\nНажмите Enter, чтобы закрыть окно...")
    except (EOFError, KeyboardInterrupt):
        pass


# --------------------------------------------------------------------------
# Настройки, список ошибок, окно программы
# --------------------------------------------------------------------------

def settings_path() -> Path:
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home()
    return base / "StihiParser" / "settings.json"


def load_settings(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def save_settings(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def format_errors_text(
    folder: Path | str, author: str, errors: list[tuple[str, str, str]]
) -> str:
    """Текст списка нескачанных стихов (по строке на стих)."""
    lines = [
        f"Не скачанные стихи: {author}" if author else "Не скачанные стихи",
        f"Папка: {folder}",
        "",
    ]
    for label, url, err in errors:
        lines.append(f"{label} — {url} — {err}")
    return "\r\n".join(lines) + "\r\n"


def write_errors_file(path: Path, text: str) -> None:
    """Атомарная запись: сначала .part, затем os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    try:
        with open(part, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.replace(part, path)
    finally:
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass


def errors_list_path(folder: Path) -> Path:
    folder = Path(folder)
    return folder.parent / f"{folder.name} — не скачанные.txt"


def remove_errors_list(folder: Path) -> bool:
    """Убирает старый автосписок; True — файла нет или он удалён."""
    try:
        errors_list_path(folder).unlink()
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def save_errors_list(
    folder: Path, author: str, errors: list[tuple[str, str, str]]
) -> Path | None:
    """Пишет список нескачанных рядом с папкой poems <ник>.

    Если ошибок нет — убирает старый файл (загрузка завершилась полностью).
    Возвращает путь к файлу или None.
    """
    folder = Path(folder)
    target = errors_list_path(folder)
    if not errors:
        remove_errors_list(folder)
        return None
    try:
        write_errors_file(target, format_errors_text(folder, author, errors))
    except OSError:
        return None
    return target


class StihiApp:
    """Главное окно: ник/ссылка, папка, прогресс, журнал, отмена."""

    POLL_MS = 80

    def __init__(self, root) -> None:
        self.root = root
        self.settings_file = settings_path()
        settings = load_settings(self.settings_file)
        last_nick = settings.get("last_nick")
        if not isinstance(last_nick, str):
            last_nick = ""
        base_dir = None
        last_folder = settings.get("last_folder")
        if isinstance(last_folder, str) and last_folder:
            candidate = Path(last_folder)
            if candidate.is_dir():
                base_dir = candidate
        self.base_dir = base_dir if base_dir is not None else script_dir()

        self.queue: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        self.stop_event: threading.Event | None = None
        self.running = False
        self.closing = False
        self.close_deadline = 0.0
        self.folder: Path | None = None
        self.author = ""
        self.errors: list[tuple[str, str, str]] = []
        self.missing: list[tuple[str, str, str]] = []
        self.summary: DownloadSummary | None = None
        self.saved = 0
        self.skipped = 0
        self.error_count = 0
        self.total = 0
        self.progress_value = 0

        self._build_ui(last_nick)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(self.POLL_MS, self._poll_queue)

    # ----- построение окна -----

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        for name in ("vista", "xpnative", "clam"):
            if name in style.theme_names():
                try:
                    style.theme_use(name)
                except tk.TclError:
                    continue
                break
        style.configure("TLabel", font=("Segoe UI", 10))
        style.configure("TButton", font=("Segoe UI", 10))
        style.configure("TEntry", font=("Segoe UI", 10))
        style.configure("Title.TLabel", font=("Segoe UI", 15, "bold"))
        style.configure("Hint.TLabel", foreground="#5f6368", font=("Segoe UI", 9))
        style.configure("Status.TLabel", font=("Segoe UI", 10))
        style.configure(
            "StatusOk.TLabel", font=("Segoe UI", 10, "bold"), foreground="#1a7f37"
        )
        style.configure(
            "StatusErr.TLabel", font=("Segoe UI", 10, "bold"), foreground="#b42318"
        )
        style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"), padding=(14, 6))

    def _build_ui(self, last_nick: str) -> None:
        self.root.title("Stihi Parser — скачивание стихов со Стихи.ру")
        self.root.minsize(680, 560)
        self.root.geometry("820x640")
        self._configure_styles()

        outer = ttk.Frame(self.root, padding=14)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(6, weight=1)

        ttk.Label(
            outer, text="Скачивание стихов со Стихи.ру", style="Title.TLabel"
        ).grid(row=0, column=0, sticky="w")
        ttk.Label(
            outer,
            text="Все стихи автора сохранятся отдельными txt-файлами. "
            "Докачка после обрыва работает сама.",
            style="Hint.TLabel",
        ).grid(row=1, column=0, sticky="w", pady=(2, 10))

        form = ttk.Frame(outer)
        form.grid(row=2, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)

        ttk.Label(form, text="Ник или ссылка:").grid(
            row=0, column=0, sticky="w", padx=(0, 8), pady=4
        )
        self.nick_var = tk.StringVar(value=last_nick)
        self.nick_entry = ttk.Entry(form, textvariable=self.nick_var)
        self.nick_entry.grid(row=0, column=1, columnspan=2, sticky="ew", pady=4)
        self.nick_entry.bind("<Return>", self._on_return)

        ttk.Label(form, text="Куда сохранять:").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=4
        )
        self.folder_var = tk.StringVar(value=str(self.base_dir))
        self.folder_entry = ttk.Entry(
            form, textvariable=self.folder_var, state="readonly"
        )
        self.folder_entry.grid(row=1, column=1, sticky="ew", pady=4)
        self.choose_btn = ttk.Button(
            form, text="Выбрать...", command=self.choose_folder
        )
        self.choose_btn.grid(row=1, column=2, sticky="e", padx=(8, 0), pady=4)
        self.reset_folder_btn = ttk.Button(
            form, text="Рядом с программой", command=self.reset_folder
        )
        self.reset_folder_btn.grid(row=1, column=3, sticky="e", padx=(8, 0), pady=4)
        ttk.Label(
            form,
            text="По умолчанию — рядом с программой; стихи лягут в подпапку "
            "«poems <ник>» внутри выбранной папки.",
            style="Hint.TLabel",
        ).grid(row=2, column=1, columnspan=3, sticky="w")

        actions = ttk.Frame(outer)
        actions.grid(row=3, column=0, sticky="ew", pady=(12, 6))
        self.action_btn = ttk.Button(
            actions, text="Скачать", style="Accent.TButton", command=self.on_action
        )
        self.action_btn.pack(side="left")
        self.open_btn = ttk.Button(
            actions, text="Открыть папку", command=self.open_folder, state="disabled"
        )
        self.open_btn.pack(side="left", padx=(8, 0))
        self.errors_btn = ttk.Button(
            actions,
            text="Сохранить список ошибок...",
            command=self.save_errors_dialog,
            state="disabled",
        )
        self.errors_btn.pack(side="left", padx=(8, 0))

        self.progress = ttk.Progressbar(outer, mode="determinate", maximum=1, value=0)
        self.progress.grid(row=4, column=0, sticky="ew", pady=(4, 8))

        self.status_var = tk.StringVar(
            value="Введите ник автора или ссылку и нажмите «Скачать»."
        )
        self.status_label = ttk.Label(
            outer,
            textvariable=self.status_var,
            style="Status.TLabel",
            wraplength=780,
        )
        self.status_label.grid(row=5, column=0, sticky="ew", pady=(0, 8))

        self.log = ScrolledText(
            outer,
            height=13,
            wrap="word",
            font=("Consolas", 9),
            state="disabled",
            relief="solid",
            borderwidth=1,
        )
        self.log.grid(row=6, column=0, sticky="nsew")

        self.footer_label = ttk.Label(
            outer,
            text="Тексты принадлежат их авторам: скачивайте для личного "
            "пользования и не публикуйте чужие стихи без разрешения.",
            style="Hint.TLabel",
            wraplength=780,
        )
        self.footer_label.grid(row=7, column=0, sticky="w", pady=(8, 0))

        outer.bind("<Configure>", self._on_resize)
        self._center_window()
        self.nick_entry.focus_set()

    def _center_window(self) -> None:
        self.root.update_idletasks()
        width, height = 820, 640
        x = max(0, (self.root.winfo_screenwidth() - width) // 2)
        y = max(0, (self.root.winfo_screenheight() - height) // 3)
        self.root.geometry(f"{width}x{height}+{x}+{y}")

    def _on_resize(self, event) -> None:
        wrap = max(280, event.width - 28)
        self.status_label.configure(wraplength=wrap)
        self.footer_label.configure(wraplength=wrap)

    # ----- мелкие помощники интерфейса -----

    def _set_status(self, text: str, kind: str = "normal") -> None:
        styles = {
            "normal": "Status.TLabel",
            "ok": "StatusOk.TLabel",
            "error": "StatusErr.TLabel",
        }
        self.status_var.set(text)
        self.status_label.configure(style=styles.get(kind, "Status.TLabel"))

    def _append_log(self, text: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _save_settings(self) -> None:
        save_settings(
            self.settings_file,
            {
                "last_nick": self.nick_var.get().strip(),
                "last_folder": str(self.base_dir),
            },
        )

    def _refresh_open_button(self) -> None:
        enabled = self.folder is not None and self.folder.is_dir()
        self.open_btn.configure(state="normal" if enabled else "disabled")

    def _refresh_errors_button(self) -> None:
        enabled = bool(self.missing or self.errors)
        self.errors_btn.configure(state="normal" if enabled else "disabled")

    def _enable_controls(self) -> None:
        self.nick_entry.configure(state="normal")
        self.choose_btn.configure(state="normal")
        self.reset_folder_btn.configure(state="normal")
        self.action_btn.configure(text="Скачать", state="normal")

    def _on_return(self, _event=None):
        if not self.running:
            self.start_download()
        return "break"

    # ----- действия пользователя -----

    def choose_folder(self) -> None:
        if self.running:
            return
        initial = self.base_dir if self.base_dir.is_dir() else script_dir()
        chosen = filedialog.askdirectory(
            parent=self.root,
            title="Куда сохранять стихи",
            initialdir=str(initial),
        )
        if not chosen:
            return
        self.base_dir = Path(chosen)
        self.folder_var.set(str(self.base_dir))
        self._save_settings()

    def reset_folder(self) -> None:
        """Возвращает папку сохранения к папке, где лежит программа."""
        if self.running:
            return
        self.base_dir = script_dir()
        self.folder_var.set(str(self.base_dir))
        self._save_settings()

    def open_folder(self) -> None:
        folder = self.folder
        if folder is None or not folder.is_dir():
            self._set_status(
                "Папка ещё не создана — она появится после сохранения первого стиха."
            )
            return
        try:
            if sys.platform == "win32":
                os.startfile(str(folder))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
        except Exception as exc:  # noqa: BLE001
            messagebox.showwarning(
                "Stihi Parser",
                f"Не удалось открыть папку:\n{folder}\n\n{exc}",
                parent=self.root,
            )

    def on_action(self) -> None:
        if self.running:
            self.stop_download()
        else:
            self.start_download()

    def start_download(self) -> None:
        if self.running:
            return
        nick = parse_author_input(self.nick_var.get())
        if not nick:
            self._set_status(
                "Не получилось понять ник или ссылку. Пример: nickname "
                "или https://stihi.ru/avtor/nickname",
                "error",
            )
            self.nick_entry.focus_set()
            return
        base_dir = self.base_dir
        try:
            base_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._set_status(
                f"Не удалось подготовить папку для сохранения: {exc}", "error"
            )
            return
        if not base_dir.is_dir():
            self._set_status("Выбранная папка для сохранения недоступна.", "error")
            return

        self._save_settings()
        self.running = True
        self.closing = False
        self.folder = None
        self.author = ""
        self.errors = []
        self.missing = []
        self.summary = None
        self.saved = 0
        self.skipped = 0
        self.error_count = 0
        self.total = 0
        self.progress_value = 0

        self.errors_btn.configure(state="disabled")
        self.open_btn.configure(state="disabled")
        self.nick_entry.configure(state="disabled")
        self.choose_btn.configure(state="disabled")
        self.reset_folder_btn.configure(state="disabled")
        self.action_btn.configure(text="Остановить", state="normal")
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        self.progress.stop()
        self.progress.configure(mode="indeterminate", maximum=100, value=0)
        self.progress.start(12)
        self._set_status("Загружаю список стихов...")

        self.stop_event = threading.Event()
        self.worker = threading.Thread(
            target=self._worker_main,
            args=(nick, base_dir, self.stop_event),
            daemon=True,
        )
        self.worker.start()

    def stop_download(self) -> None:
        if not self.running or self.stop_event is None:
            return
        self.stop_event.set()
        self.action_btn.configure(state="disabled")
        self._set_status("Останавливаю загрузку...")

    def _worker_main(self, nick: str, base_dir: Path, stop_event) -> None:
        def on_event(event: str, data: dict) -> None:
            self.queue.put(("event", event, data))

        try:
            summary = download_poems(
                nick, base_dir, stop_event=stop_event, on_event=on_event
            )
            self.queue.put(("done", summary, None))
        except Cancelled:
            self.queue.put(("cancelled", None, None))
        except Exception as exc:  # noqa: BLE001
            self.queue.put(("error", None, str(exc)))

    # ----- обработка событий из рабочего потока -----

    def _poll_queue(self) -> None:
        if self.closing:
            return
        try:
            while True:
                kind, payload, data = self.queue.get_nowait()
                if kind == "event":
                    self._handle_event(payload, data)
                elif kind == "done":
                    self._finish(payload)
                elif kind == "cancelled":
                    self._finish_cancelled_from_list()
                else:
                    self._fail(data)
        except queue.Empty:
            pass
        except tk.TclError:
            return
        if not self.closing:
            try:
                self.root.after(self.POLL_MS, self._poll_queue)
            except tk.TclError:
                pass

    def _handle_event(self, event: str, data: dict) -> None:
        if event == "info":
            self._set_status(data["message"])
            self._append_log(data["message"])
        elif event == "notice":
            self._set_status(data["message"])
            self._append_log(f"  {data['message']}")
        elif event == "list":
            self.author = data["author"]
            self.folder = Path(data["folder"])
            self.total = int(data["total"])
            self.saved = 0
            self.skipped = 0
            self.error_count = 0
            self.progress_value = 0
            self.progress.stop()
            self.progress.configure(
                mode="determinate", maximum=max(1, self.total), value=0
            )
            self._append_log("")
            self._append_log(f"Автор: {self.author}")
            self._append_log(f"Найдено стихов: {self.total}")
            self._append_log(f"Папка: {self.folder}")
            self._append_log(f"Уже скачано раньше: {data['existing']}")
            self._append_log("")
            self._set_status(
                f"Автор: {self.author}. Стихов: {self.total}. "
                f"Уже скачано раньше: {data['existing']}."
            )
            self._refresh_open_button()
        elif event == "poem":
            index = int(data["index"])
            total = int(data["total"])
            self.progress_value = index
            self.progress.configure(value=index)
            if data["status"] == "saved":
                self.saved += 1
                state = "сохранено"
            elif data["status"] == "skipped":
                self.skipped += 1
                state = "уже есть"
            else:
                self.error_count += 1
                state = f"ОШИБКА: {data['error']}"
            self._append_log(f"[{index}/{total}] {data['label']} — {state}")
            percent = int(index * 100 / total) if total else 100
            self._set_status(
                f"Стих {index} из {total} ({percent}%) · сохранено {self.saved}, "
                f"уже есть {self.skipped}, ошибок {self.error_count}"
            )
            self._refresh_open_button()

    def _finish(self, summary: DownloadSummary) -> None:
        self.running = False
        self.stop_event = None
        self.worker = None
        self.summary = summary
        self.errors = list(summary.errors)
        self.missing = list(summary.missing)
        self.error_count = len(self.errors)
        if summary.author:
            self.author = summary.author
        if summary.folder is not None:
            self.folder = summary.folder
            self.saved = summary.saved
            self.skipped = summary.skipped
            self.total = summary.total

        self._enable_controls()
        self.progress.stop()
        self.progress.configure(
            mode="determinate", maximum=max(1, self.total), value=self.progress_value
        )

        view = describe_summary(summary)
        for line in view.log_lines:
            self._append_log(line)
        self._set_status(view.status_text, view.status_kind)
        self._refresh_open_button()
        self._refresh_errors_button()

    def _finish_cancelled_from_list(self) -> None:
        self.running = False
        self.stop_event = None
        self.worker = None
        self._enable_controls()
        self.progress.stop()
        self.progress.configure(mode="determinate", maximum=1, value=0)
        self._set_status("Загрузка остановлена.")
        self._append_log("Загрузка остановлена.")
        self._refresh_open_button()
        self._refresh_errors_button()

    def _fail(self, message: str) -> None:
        self.running = False
        self.stop_event = None
        self.worker = None
        self._enable_controls()
        self.progress.stop()
        self.progress.configure(mode="determinate", maximum=1, value=0)
        self._set_status(f"Не удалось загрузить страницу автора: {message}", "error")
        self._append_log(f"Не удалось загрузить страницу автора: {message}")
        self._refresh_open_button()
        self._refresh_errors_button()

    def save_errors_dialog(self) -> None:
        entries = self.missing or self.errors
        if not entries:
            return
        initial_dir = (
            self.folder.parent if self.folder is not None else self.base_dir
        )
        if not initial_dir.is_dir():
            initial_dir = script_dir()
        chosen = filedialog.asksaveasfilename(
            parent=self.root,
            title="Сохранить список нескачанных",
            defaultextension=".txt",
            initialfile="не скачанные.txt",
            initialdir=str(initial_dir),
            filetypes=[("Текстовый файл", "*.txt"), ("Все файлы", "*.*")],
        )
        if not chosen:
            return
        folder_for_text = self.folder if self.folder is not None else self.base_dir
        text = format_errors_text(folder_for_text, self.author, entries)
        try:
            write_errors_file(Path(chosen), text)
        except OSError as exc:
            messagebox.showerror(
                "Stihi Parser",
                f"Не удалось сохранить файл:\n{exc}",
                parent=self.root,
            )
            return
        self._append_log(f"Список нескачанных сохранён: {chosen}")
        self._set_status(f"Список нескачанных сохранён: {chosen}")

    # ----- закрытие окна -----

    def on_close(self) -> None:
        if not self.running:
            self._save_settings()
            self.root.destroy()
            return
        answer = messagebox.askyesno(
            "Stihi Parser",
            "Идёт загрузка. Остановить её и закрыть программу?",
            parent=self.root,
        )
        if not answer:
            return
        if self.stop_event is not None:
            self.stop_event.set()
        self.closing = True
        self.action_btn.configure(state="disabled")
        self.nick_entry.configure(state="disabled")
        self.choose_btn.configure(state="disabled")
        self.reset_folder_btn.configure(state="disabled")
        self._set_status("Останавливаю загрузку и закрываю...")
        self._save_settings()
        self.close_deadline = time.monotonic() + 3.0
        self.root.after(60, self._wait_before_close)

    def _wait_before_close(self) -> None:
        if (
            self.worker is not None
            and self.worker.is_alive()
            and time.monotonic() < self.close_deadline
        ):
            self.root.after(60, self._wait_before_close)
            return
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def _enable_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        try:
            import ctypes

            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _out(text: str = "") -> None:
    if sys.stdout is not None:
        print(text)


def _info(text: str) -> None:
    """Показать текст: в консоли печатью, в windowed-exe — окном сообщения."""
    if sys.stdout is not None:
        print(text)
        return
    if tk is not None and messagebox is not None:
        try:
            box_root = tk.Tk()
            box_root.withdraw()
            try:
                messagebox.showinfo("Stihi Parser", text, parent=box_root)
            finally:
                box_root.destroy()
        except Exception:  # noqa: BLE001
            pass


def console_entry() -> int:
    """Консольный запуск с паузой в конце (как в старом консольном режиме)."""
    code = 0
    try:
        code = console_main()
    finally:
        pause_before_close()
    return code


def _console_fallback(reason: str) -> int:
    _out(reason)
    if sys.stdin is None:
        return 1
    return console_entry()


def run_gui() -> int:
    if tk is None:
        return _console_fallback("Tkinter не найден — запускаю консольный режим.")
    _enable_dpi_awareness()
    try:
        root = tk.Tk()
    except Exception as exc:  # noqa: BLE001
        return _console_fallback(
            f"Не удалось открыть окно: {exc}. Запускаю консольный режим."
        )
    StihiApp(root)
    try:
        root.mainloop()
    finally:
        try:
            root.destroy()
        except Exception:  # noqa: BLE001
            pass
    return 0


HELP_TEXT = (
    "Stihi Parser — скачивание стихов со Стихи.ру\n"
    "\n"
    "Запуск без ключей открывает окно программы.\n"
    "  --console   консольный режим (для скриптов и проверок)\n"
    "  --version   показать версию\n"
    "  --help      эта справка\n"
    "\n"
    "В собранном exe окно всегда оконное, а ключи --console/--version/--help\n"
    "предназначены для запуска из исходников: python src\\stihi.py --console"
)

CONSOLE_UNAVAILABLE_TEXT = (
    "В собранном exe программа работает в оконном режиме.\n"
    "Для консольного режима запустите из исходников:\n"
    "python src\\stihi.py --console"
)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if any(a in ("-h", "--help") for a in args):
        _info(HELP_TEXT)
        return 0
    if any(a in ("-V", "--version") for a in args):
        _info(f"Stihi Parser {APP_VERSION}")
        return 0
    if any(a in ("--console", "--cli") for a in args):
        if sys.stdin is None:
            _info(CONSOLE_UNAVAILABLE_TEXT)
            return 0
        return console_entry()
    if args:
        _info(f"Неизвестный аргумент: {args[0]}. Запустите с --help.")
        return 2
    if tk is None:
        return _console_fallback("Tkinter не найден — запускаю консольный режим.")
    return run_gui()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
