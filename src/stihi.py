#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Скачивание всех стихов автора со Стихи.ру в txt-файлы с докачкой."""

from __future__ import annotations

import atexit
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import ssl
from html.parser import HTMLParser
from pathlib import Path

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

_last_request = 0.0
_delay_multiplier = 1.0
_blocked_streak = 0
_network_streak = 0
_cookie_file: str | None = None


class HttpError(RuntimeError):
    """Сайт ответил не 200."""

    def __init__(self, code: int) -> None:
        super().__init__(f"сайт ответил HTTP {code}")
        self.code = code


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


def slow_down() -> None:
    """После сигнала об ограничении запросов делаем паузы длиннее."""
    global _delay_multiplier
    _delay_multiplier = min(4.0, _delay_multiplier * 1.5)


# --------------------------------------------------------------------------
# Загрузка страниц
# --------------------------------------------------------------------------

def _fetch_curl(url: str) -> bytes:
    fd, tmp = tempfile.mkstemp(suffix=".html")
    os.close(fd)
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
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=TIMEOUT + 10,
            encoding="utf-8", errors="replace",
        )
        code = (proc.stdout or "").strip()
        if proc.returncode != 0:
            err = (proc.stderr or "").strip() or f"код {proc.returncode}"
            raise RuntimeError(f"ошибка сети: {err}")
        if code != "200":
            try:
                raise HttpError(int(code))
            except ValueError:
                raise RuntimeError(f"сайт ответил HTTP {code}") from None
        with open(tmp, "rb") as fh:
            return fh.read()
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _fetch_urllib(url: str) -> bytes:
    ctx = ssl.create_default_context()
    try:
        import certifi  # необязателен, но помогает с сертификатом сайта
        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx) as resp:
        return resp.read()


def _fetch_once(url: str) -> bytes:
    global _last_request
    wait = DELAY * _delay_multiplier + random.uniform(0.0, JITTER * _delay_multiplier)
    if _last_request:
        elapsed = time.monotonic() - _last_request
        if elapsed < wait:
            time.sleep(wait - elapsed)
    try:
        if shutil.which("curl"):
            return _fetch_curl(url)
        return _fetch_urllib(url)
    finally:
        _last_request = time.monotonic()


CAPTCHA_MARKERS = (
    "captcha",
    "подтвердите, что вы не робот",
    "проверка, что вы не робот",
    "доступ ограничен",
    "слишком много запросов",
)


def check_not_blocked_page(html: str) -> None:
    """Если вместо страницы показана проверка/ограничение — понятная ошибка."""
    low = html.lower()
    if any(marker in low for marker in CAPTCHA_MARKERS):
        raise RuntimeError(
            "сайт показал проверку или ограничил доступ — подождите и запустите снова"
        )


def fetch(url: str) -> str:
    """Скачивает страницу и возвращает текст в кодировке сайта.

    Если сайт временно ограничил запросы (403/429/503), делает паузу
    подольше и пробует ещё раз, а последующие паузы увеличивает.
    """
    global _blocked_streak, _network_streak
    last_error: Exception | None = None
    for attempt in range(1, RETRIES + 1):
        try:
            raw = _fetch_once(url)
            _blocked_streak = 0
            _network_streak = 0
            return raw.decode("windows-1251", errors="replace")
        except HttpError as exc:
            last_error = exc
            if attempt < RETRIES and exc.code in BLOCK_STATUSES:
                slow_down()
                pause = BLOCK_PAUSE * attempt
                print(
                    f"\n  Сайт ограничил запросы (HTTP {exc.code}). "
                    f"Пауза {pause} с, потом повтор..."
                )
                time.sleep(pause)
            elif attempt < RETRIES:
                # Обычная ошибка сайта — короткая пауза, без долгих ожиданий.
                time.sleep(1.5 * attempt)
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            # Обрыв связи — короткие повторы. Долгих пауз здесь нет.
            if attempt < RETRIES:
                time.sleep(1.5 * attempt)
    if isinstance(last_error, HttpError) and last_error.code in BLOCK_STATUSES:
        _blocked_streak += 1
    elif not isinstance(last_error, HttpError):
        _network_streak += 1
    raise RuntimeError(str(last_error))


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
    """Возвращает ник автора из ника или ссылки на профиль."""
    value = value.strip()
    if not value:
        return ""
    match = re.search(r"/avtor/([^/?#&]+)", value)
    if match:
        return urllib.parse.unquote(match.group(1)).strip()
    if "://" in value or "stihi.ru" in value.lower():
        return ""
    return value.strip("/").strip()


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
    # Зарезервированные имена Windows
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])", name):
        name = "_" + name
    if len(name) > MAX_TITLE_LEN:
        name = name[:MAX_TITLE_LEN].rstrip(" .")
    return name


def date_from_pid(pid: str) -> str:
    if len(pid) >= 8 and pid[:8].isdigit():
        return f"{pid[:4]}-{pid[4:6]}-{pid[6:8]}"
    return pid


def make_filename(pid: str, title: str, folder: Path | None = None) -> str:
    safe = sanitize_filename(title)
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

def load_poem_list(nick: str) -> tuple[str, list[tuple[str, str]]]:
    quoted = urllib.parse.quote(nick, safe="")
    url = f"{BASE_URL}/avtor/{quoted}"
    first_html = fetch(url)
    page = ProfileParser()
    page.feed(first_html)
    if not page.poems:
        check_not_blocked_page(first_html)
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
        url = f"{BASE_URL}/avtor/{quoted}&s={start}"
        html = fetch(url)
        page = ProfileParser()
        page.feed(html)
        entries = page.poems
        if not entries:
            check_not_blocked_page(html)
            break
        if add(entries) == 0:
            break
        start += 50
    return author, poems


def script_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def format_progress(done: int, total: int) -> str:
    """Строка прогресса: номер, процент и полоска."""
    width = max(2, len(str(total)))
    percent = int(done * 100 / total) if total else 100
    filled = int(round(PROGRESS_WIDTH * done / total)) if total else PROGRESS_WIDTH
    bar = "#" * filled + "-" * (PROGRESS_WIDTH - filled)
    return f"[{done:>{width}}/{total}] {percent:>3}% [{bar}]"


def main() -> int:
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

    print("Загружаю список стихов...")
    try:
        author, poems = load_poem_list(nick)
    except KeyboardInterrupt:
        print("\nПрервано. Запустите скрипт снова.")
        return 130
    except Exception as exc:  # noqa: BLE001
        print(f"Не удалось загрузить страницу автора: {exc}")
        return 1

    if not poems:
        print("На странице автора не найдено ни одного стихотворения.")
        return 1

    safe_nick = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", nick).strip(" .") or "author"
    folder = script_dir() / f"poems {safe_nick}"
    existing = find_existing_ids(folder)

    print()
    print(f"Автор: {author}")
    print(f"Найдено стихов: {len(poems)}")
    print(f"Папка: {folder}")
    print(f"Уже скачано: {len(existing)}")
    print()

    saved = skipped = 0
    errors: list[tuple[str, str, str]] = []
    total = len(poems)

    try:
        for index, (href, list_title) in enumerate(poems, 1):
            url = BASE_URL + href
            pid = make_poem_id(href)
            label = clean_title(list_title) or pid

            if pid in existing:
                skipped += 1
                print(f"{format_progress(index, total)} {label} — уже есть")
                continue

            try:
                html = fetch(url)
                page = PoemParser()
                page.feed(html)
                title = clean_title(page.title) or clean_title(list_title)
                text = page.text
                if not text.strip():
                    check_not_blocked_page(html)
                    raise RuntimeError("не найден текст стихотворения")
                save_poem(folder, pid, title, text, url)
                existing.add(pid)
                saved += 1
                print(f"{format_progress(index, total)} {title or pid} — сохранено")
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001
                errors.append((pid, url, str(exc)))
                print(f"{format_progress(index, total)} {label} — ОШИБКА: {exc}")
                if _blocked_streak >= 1:
                    print()
                    print(
                        "Сайт ограничил запросы даже после пауз. "
                        "Останавливаюсь, чтобы не усугублять."
                    )
                    print(
                        "Подождите несколько минут и запустите скрипт снова — "
                        "уже скачанное останется, недостающее докачается."
                    )
                    return 1
                if _network_streak >= 3:
                    print()
                    print(
                        "Несколько стихов подряд не скачались из-за связи. "
                        "Проверьте интернет и запустите скрипт снова — "
                        "уже скачанное останется, недостающее докачается."
                    )
                    return 1
    except KeyboardInterrupt:
        print("\n\nПрервано. Запустите скрипт снова — недостающие стихи докачаются.")
        return 130

    print()
    print(f"Готово: сохранено {saved}, уже было {skipped}, ошибок {len(errors)}.")
    if errors:
        print("Не скачались:")
        for _, url, err in errors:
            print(f"  {url} — {err}")
        print("Запустите скрипт ещё раз — он докачает только недостающие стихи.")
        return 1
    return 0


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


if __name__ == "__main__":
    exit_code = 0
    try:
        exit_code = main()
    finally:
        pause_before_close()
    sys.exit(exit_code)
