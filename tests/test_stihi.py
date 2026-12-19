# -*- coding: utf-8 -*-
"""Автотесты Stihi Parser: разбор синтетических страниц, имена файлов,
докачка, остановка при ограничениях и отмена (без сети и без tkinter).

Запуск из корня проекта:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import stihi  # noqa: E402


def profile_page(author: str, links: list[tuple[str, str]]) -> str:
    items = "".join(
        f'<a class="poemlink" href="{href}">{title}</a>\n' for href, title in links
    )
    return f"<html><body><h1>{author}</h1>\n{items}</body></html>"


def poem_page(title: str, lines: list[str]) -> str:
    body = "<br>".join(lines)
    h1 = f"<h1>{title}</h1>" if title else ""
    return f"<html><body>{h1}<div class=\"text\">{body}</div></body></html>"


LINKS = [
    ("/2026/01/15/111", "Первый стих"),
    ("/2026/01/15/222", "Второй стих"),
    ("/2026/01/15/333", "Третий стих"),
]


class TestParsers(unittest.TestCase):
    def test_profile_parser(self):
        html = profile_page("Автор Тест", LINKS) + (
            '<a href="/2026/01/15/999">не стих</a>'
            '<a class="poemlink" href="https://stihi.ru/avtor/x">профиль</a>'
        )
        parser = stihi.ProfileParser()
        parser.feed(html)
        self.assertEqual(parser.author, "Автор Тест")
        self.assertEqual(parser.poems, LINKS)

    def test_poem_parser_title_and_lines(self):
        html = (
            "<h1> Название </h1>"
            "<div class=\"text\">Строка один<br>Строка два<br><br>"
            "Строка три&nbsp;с пробелом</div>"
        )
        parser = stihi.PoemParser()
        parser.feed(html)
        self.assertEqual(parser.title, "Название")
        self.assertEqual(
            parser.text,
            "Строка один\nСтрока два\n\nСтрока три с пробелом",
        )

    def test_poem_parser_without_title_and_nested_div(self):
        html = '<div class="text">Раз<div>Два</div>Три</div>'
        parser = stihi.PoemParser()
        parser.feed(html)
        self.assertEqual(parser.title, "")
        self.assertEqual(parser.text, "РазДваТри")

    def test_parse_author_input(self):
        for value, expected in [
            ("nickname", "nickname"),
            ("  nickname  ", "nickname"),
            ("/nickname/", "nickname"),
            ("https://stihi.ru/avtor/nickname", "nickname"),
            ("https://stihi.ru/avtor/nickname/", "nickname"),
            ("https://stihi.ru/avtor/%D0%B0%D0%B2%D1%82%D0%BE%D1%80", "автор"),
            ("stihi.ru/avtor/nickname?x=1", "nickname"),
            ("/avtor/%D0%B0%D0%B2%D1%82%D0%BE%D1%80", "автор"),
            ("https://stihi.ru/2026/01/15/1", ""),
            ("https://example.org/avtor/nickname", ""),
            ("https://stihi.ru.evil.org/avtor/nickname", ""),
            ("https://evil.test/?u=https://stihi.ru/avtor/nickname", ""),
            ("http://[::1/avtor/nickname", ""),
            ("http://]/avtor/x", ""),
            ("http://www.stihi.ru/avtor/nickname?x=1", "nickname"),
            ("//stihi.ru/avtor/nickname", "nickname"),
            ("/avtor/nickname", "nickname"),
            ("nickname/extra", ""),
            ("", ""),
        ]:
            with self.subTest(value=value):
                self.assertEqual(stihi.parse_author_input(value), expected)

    def test_ids_titles_and_names(self):
        self.assertEqual(stihi.make_poem_id("/2026/01/15/1234"), "202601151234")
        self.assertEqual(stihi.date_from_pid("202601151234"), "2026-01-15")
        self.assertEqual(stihi.clean_title("  ***  "), "")
        self.assertEqual(stihi.clean_title("* * *"), "")
        self.assertEqual(stihi.clean_title(" Название\u00a0с пробелом "), "Название с пробелом")
        self.assertEqual(stihi.sanitize_filename('a<b>:c/d\\e|f?g*h"'), "a_b__c_d_e_f_g_h_")
        self.assertEqual(stihi.sanitize_filename("CON"), "_CON")
        self.assertEqual(stihi.sanitize_filename("CON.txt"), "_CON.txt")
        self.assertEqual(stihi.sanitize_filename("NUL.log"), "_NUL.log")
        self.assertEqual(stihi.sanitize_filename("com1.tar.gz"), "_com1.tar.gz")
        self.assertEqual(stihi.sanitize_filename("CONSOLE.txt"), "CONSOLE.txt")
        self.assertEqual(stihi.sanitize_filename("x" * 150), "x" * stihi.MAX_TITLE_LEN)
        self.assertEqual(
            stihi.make_filename("202601151234", "Первый стих"),
            "Первый стих (202601151234).txt",
        )
        self.assertEqual(stihi.make_filename("202601151234", "***"), "2026-01-15.txt")

    def test_untitled_names_do_not_collide(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            first = stihi.make_filename("202601151234", "***", folder)
            self.assertEqual(first, "2026-01-15.txt")
            (folder / first).write_text("x", encoding="utf-8")
            second = stihi.make_filename("202601151235", "***", folder)
            self.assertEqual(second, "2026-01-15 (2).txt")
            (folder / second).write_text("x", encoding="utf-8")
            third = stihi.make_filename("202601151236", "***", folder)
            self.assertEqual(third, "2026-01-15 (3).txt")


class TestFiles(unittest.TestCase):
    def test_save_poem_format_and_find_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "poems nickname"
            path = stihi.save_poem(
                folder,
                "202601151234",
                "Первый стих",
                "Строка один\nСтрока два",
                "https://stihi.ru/2026/01/15/1234",
            )
            self.assertEqual(path.name, "Первый стих (202601151234).txt")
            raw = path.read_bytes()
            self.assertIn(b"\r\n", raw)
            self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
            text = raw.decode("utf-8")
            self.assertEqual(
                text,
                "Первый стих\r\n"
                "Ссылка: https://stihi.ru/2026/01/15/1234\r\n"
                "\r\n"
                "Строка один\r\nСтрока два\r\n",
            )
            self.assertEqual(stihi.id_from_file(path), "202601151234")
            # Пустой файл и .part не считаются скачанными.
            (folder / "пусто.txt").write_text("", encoding="utf-8")
            (folder / "недописанный.part").write_text(
                "Ссылка: https://stihi.ru/2026/01/15/7777", encoding="utf-8"
            )
            self.assertEqual(stihi.find_existing_ids(folder), {"202601151234"})
            self.assertFalse((folder / (path.name + ".part")).exists())

    def test_id_from_filename_fallback(self):
        self.assertEqual(stihi.id_from_filename("Стих (202601151234).txt"), "202601151234")
        self.assertEqual(stihi.id_from_filename("202601151234.txt"), "202601151234")
        self.assertEqual(stihi.id_from_filename("2026-01-15.txt"), "")
        self.assertEqual(stihi.id_from_filename("Я (202601151234) копия.txt"), "")

    def test_empty_txt_with_id_name_is_not_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "empty_id (2026011566).txt").write_bytes(b"")
            (folder / "2026011567.txt").write_bytes(b"")
            (folder / "пустой_файл.txt").write_bytes(b"")
            self.assertEqual(stihi.find_existing_ids(folder), set())

    def test_find_existing_ids_uses_filename_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            # Старые файлы без строки «Ссылка:» — ID берётся из имени.
            (folder / "Старый стих (202601151234).txt").write_text(
                "без ссылки", encoding="utf-8"
            )
            (folder / "202601151235.txt").write_text("без ссылки", encoding="utf-8")
            (folder / "просто заметка.txt").write_text("без id", encoding="utf-8")
            self.assertEqual(
                stihi.find_existing_ids(folder),
                {"202601151234", "202601151235"},
            )


class Site:
    """Фейковый Стихи.ру: отдаёт подготовленные страницы и считает запросы."""

    def __init__(self, profile: str, poems: dict[str, object]):
        self.profile = profile
        self.poems = poems
        self.calls: list[str] = []

    def fetch_once(self, url: str) -> bytes:
        self.calls.append(url)
        if "/avtor/" in url:
            page: object = self.profile
        else:
            path = url.replace(stihi.BASE_URL, "")
            page = self.poems[path]
        if isinstance(page, Exception):
            raise page
        if callable(page):
            page = page()
        assert isinstance(page, str)
        return page.encode("windows-1251")


class NoWaitCase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.multiple(stihi, DELAY=0, JITTER=0, BLOCK_PAUSE=0)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Паузы при повторах не ждём: тесты не должны спать секундами.
        sleep_patcher = mock.patch.object(stihi.Fetcher, "sleep", return_value=None)
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.events: list[tuple[str, dict]] = []

    def on_event(self, event: str, payload: dict) -> None:
        self.events.append((event, payload))

    def run_download(self, site: Site, nick: str, **kwargs):
        return stihi.download_poems(
            nick,
            self.base,
            fetch_once=site.fetch_once,
            on_event=self.on_event,
            **kwargs,
        )


class TestDownload(NoWaitCase):
    def test_saves_all_and_skips_on_second_run(self):
        site = Site(
            profile_page("Автор Тест", LINKS),
            {
                "/2026/01/15/111": poem_page("Первый стих", ["Раз", "Два"]),
                "/2026/01/15/222": poem_page("Второй стих", ["Три"]),
                "/2026/01/15/333": poem_page("", ["Четыре"]),
            },
        )
        summary = self.run_download(site, "nickname")
        self.assertEqual(summary.status, "done")
        self.assertEqual(summary.author, "Автор Тест")
        self.assertEqual(summary.total, 3)
        self.assertEqual(summary.saved, 3)
        self.assertEqual(summary.skipped, 0)
        self.assertEqual(summary.errors, [])
        folder = self.base / "poems nickname"
        self.assertEqual(summary.folder, folder)
        self.assertEqual(
            sorted(p.name for p in folder.glob("*.txt")),
            sorted(
                [
                    "Первый стих (20260115111).txt",
                    "Второй стих (20260115222).txt",
                    "Третий стих (20260115333).txt",
                ]
            ),
        )
        self.assertEqual(len(site.calls), 1 + 3)
        poem_events = [p for e, p in self.events if e == "poem"]
        self.assertEqual([p["status"] for p in poem_events], ["saved"] * 3)
        self.assertEqual([p["index"] for p in poem_events], [1, 2, 3])
        self.assertTrue(all(p["total"] == 3 for p in poem_events))

        # Повторный запуск: все стихи уже есть, к сайту за стихами не идём.
        self.events.clear()
        site.calls.clear()
        again = self.run_download(site, "nickname")
        self.assertEqual(again.status, "done")
        self.assertEqual(again.saved, 0)
        self.assertEqual(again.skipped, 3)
        self.assertEqual(again.existing_before, 3)
        self.assertEqual(site.calls, [f"{stihi.BASE_URL}/avtor/nickname"])

    def test_untitled_same_day_files_get_numbers(self):
        links = [
            ("/2026/01/15/111", "***"),
            ("/2026/01/15/222", "***"),
        ]
        site = Site(
            profile_page("Автор", links),
            {
                "/2026/01/15/111": poem_page("***", ["Первый"]),
                "/2026/01/15/222": poem_page("", ["Второй"]),
            },
        )
        summary = self.run_download(site, "nickname")
        self.assertEqual(summary.status, "done")
        folder = summary.folder
        self.assertTrue((folder / "2026-01-15.txt").is_file())
        self.assertTrue((folder / "2026-01-15 (2).txt").is_file())

    def test_poem_error_is_recorded_and_download_continues(self):
        site = Site(
            profile_page("Автор", LINKS[:3]),
            {
                "/2026/01/15/111": poem_page("Первый стих", ["Раз"]),
                "/2026/01/15/222": "<html><body><h1>Пусто</h1></body></html>",
                "/2026/01/15/333": poem_page("Третий стих", ["Три"]),
            },
        )
        summary = self.run_download(site, "nickname")
        self.assertEqual(summary.status, "errors")
        self.assertEqual(summary.saved, 2)
        self.assertEqual(len(summary.errors), 1)
        label, url, error = summary.errors[0]
        self.assertEqual(url, f"{stihi.BASE_URL}/2026/01/15/222")
        self.assertIn("не найден текст", error)
        self.assertEqual(len(site.calls), 4)

    def test_captcha_stops_download_after_first_poem(self):
        captcha = "<html><body>Подтвердите, что вы не робот</body></html>"
        site = Site(
            profile_page("Автор", LINKS),
            {
                "/2026/01/15/111": captcha,
                "/2026/01/15/222": poem_page("Второй стих", ["Три"]),
                "/2026/01/15/333": poem_page("Третий стих", ["Четыре"]),
            },
        )
        summary = self.run_download(site, "nickname")
        self.assertEqual(summary.status, "blocked")
        self.assertEqual(summary.saved, 0)
        self.assertEqual(len(summary.errors), 1)
        # Профиль + первая попытка стиха; к остальным стихам не ходим.
        self.assertEqual(len(site.calls), 2)
        self.assertFalse((self.base / "poems nickname").exists())
        # Автосписок: первая ошибка и оставшиеся необработанные стихи.
        self.assertIsNotNone(summary.errors_file)
        text = summary.errors_file.read_text(encoding="utf-8")
        self.assertIn("сайт показал проверку", text)
        self.assertEqual(text.count("загрузка остановлена"), 2)

    def test_captcha_inside_text_block_stops_and_is_not_saved(self):
        captcha_with_text = (
            "<html><body><h1>Проверка</h1>"
            '<div class="text">Подтвердите, что вы не робот</div></body></html>'
        )
        site = Site(
            profile_page("Автор", LINKS),
            {
                "/2026/01/15/111": captcha_with_text,
                "/2026/01/15/222": poem_page("Второй стих", ["Три"]),
                "/2026/01/15/333": poem_page("Третий стих", ["Четыре"]),
            },
        )
        summary = self.run_download(site, "nickname")
        self.assertEqual(summary.status, "blocked")
        self.assertEqual(summary.saved, 0)
        self.assertEqual(len(site.calls), 2)
        folder = self.base / "poems nickname"
        self.assertFalse(folder.exists())
        self.assertEqual(len(summary.errors), 1)

    def test_block_page_variants_inside_and_outside_text(self):
        variants = {
            "bare-captcha-in-text": (
                "<html><body><h1>Проверка</h1>"
                '<div class="text">captcha</div></body></html>'
            ),
            "marker-in-form-outside-text": (
                '<html><body><form action="/captcha">'
                "<h1>Проверка</h1>"
                '<div class="text">Введите пароль</div>'
                "</form></body></html>"
            ),
            "picture-code-phrase": (
                "<html><body><h1>Проверка</h1>"
                '<div class="text">Введите символы с картинки</div>'
                "</body></html>"
            ),
        }
        for name, page in variants.items():
            with self.subTest(name=name):
                base = Path(self._tmp.name) / name
                base.mkdir()
                site = Site(
                    profile_page("Автор", LINKS),
                    {
                        "/2026/01/15/111": page,
                        "/2026/01/15/222": poem_page("Второй стих", ["Три"]),
                        "/2026/01/15/333": poem_page("Третий стих", ["Четыре"]),
                    },
                )
                summary = stihi.download_poems(
                    "nickname",
                    base,
                    fetch_once=site.fetch_once,
                    on_event=self.on_event,
                )
                self.assertEqual(summary.status, "blocked")
                self.assertEqual(summary.saved, 0)
                self.assertEqual(len(site.calls), 2)
                self.assertFalse((base / "poems nickname").exists())

    def test_html_outside_text_strips_poem_block_and_title(self):
        html = (
            "<title>Captcha</title>"
            '<h1>Заголовок</h1><div class="text">текст стиха'
            "<div>вложенный кусок</div></div>"
            "<p>внешний текст</p><form>captcha</form>"
        )
        outside = stihi.html_outside_text(html)
        self.assertNotIn("Captcha", outside)
        self.assertNotIn("Заголовок", outside)
        self.assertIn("внешний текст", outside)
        self.assertIn("captcha", outside)
        self.assertNotIn("текст стиха", outside)
        self.assertNotIn("вложенный кусок", outside)

    def test_real_poem_with_captcha_title_is_saved(self):
        site = Site(
            profile_page("Автор", LINKS),
            {
                "/2026/01/15/111": poem_page(
                    "Captcha", ["Я смотрю на captcha в окне", "И улыбаюсь весне"]
                ),
                "/2026/01/15/222": poem_page("Второй стих", ["Три"]),
                "/2026/01/15/333": poem_page("Третий стих", ["Четыре"]),
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            summary = stihi.download_poems(
                "nickname", Path(tmp), fetch_once=site.fetch_once
            )
            self.assertEqual(summary.status, "done")
            self.assertEqual(summary.saved, 3)
            self.assertEqual(len(site.calls), 4)

    def test_poem_mentioning_captcha_is_saved(self):
        site = Site(
            profile_page("Автор", [LINKS[0]]),
            {
                "/2026/01/15/111": poem_page(
                    "Капча", ["Я смотрю на captcha в окне", "И улыбаюсь весне"]
                )
            },
        )
        summary = self.run_download(site, "nickname")
        self.assertEqual(summary.status, "done")
        self.assertEqual(summary.saved, 1)
        folder = self.base / "poems nickname"
        saved = list(folder.glob("*.txt"))
        self.assertEqual(len(saved), 1)
        self.assertIn("captcha", saved[0].read_text(encoding="utf-8"))

    def test_auto_errors_file_created_and_removed_after_success(self):
        site = Site(
            profile_page("Автор", LINKS),
            {
                "/2026/01/15/111": poem_page("Первый стих", ["Раз"]),
                "/2026/01/15/222": "<html><body><h1>Пусто</h1></body></html>",
                "/2026/01/15/333": poem_page("Третий стих", ["Три"]),
            },
        )
        summary = self.run_download(site, "nickname")
        self.assertEqual(summary.status, "errors")
        self.assertIsNotNone(summary.errors_file)
        self.assertFalse(summary.auto_save_failed)
        self.assertEqual(
            summary.errors_file,
            self.base / "poems nickname — не скачанные.txt",
        )
        text = summary.errors_file.read_text(encoding="utf-8")
        self.assertIn("Второй стих", text)
        self.assertNotIn("Первый стих", text)
        # Докачка: недостающий стих скачался — старый файл ошибок убран.
        site.poems["/2026/01/15/222"] = poem_page("Второй стих", ["Два"])
        again = self.run_download(site, "nickname")
        self.assertEqual(again.status, "done")
        self.assertEqual(again.saved, 1)
        self.assertEqual(again.skipped, 2)
        self.assertIsNone(again.errors_file)
        self.assertFalse(summary.errors_file.exists())

    def test_clean_cancel_keeps_old_errors_file_then_done_removes_it(self):
        old_errors = [("Старый стих", "https://stihi.ru/2026/01/15/999", "обрыв")]
        old_file = stihi.save_errors_list(self.base / "poems nickname", "Автор", old_errors)
        self.assertTrue(old_file.is_file())
        stop = threading.Event()
        site = Site(
            profile_page("Автор", LINKS),
            {
                "/2026/01/15/111": poem_page("Первый стих", ["Раз"]),
                "/2026/01/15/222": poem_page("Второй стих", ["Два"]),
                "/2026/01/15/333": poem_page("Третий стих", ["Три"]),
            },
        )

        def on_event(event: str, payload: dict) -> None:
            self.on_event(event, payload)
            if event == "poem" and payload["status"] == "saved":
                stop.set()

        cancelled = stihi.download_poems(
            "nickname",
            self.base,
            fetch_once=site.fetch_once,
            stop_event=stop,
            on_event=on_event,
        )
        self.assertEqual(cancelled.status, "cancelled")
        self.assertEqual(cancelled.errors, [])
        self.assertIsNone(cancelled.errors_file)
        # Старый список ошибок не тронут, пока загрузка не завершилась успешно.
        self.assertTrue(old_file.exists())
        self.assertIn("Старый стих", old_file.read_text(encoding="utf-8"))

        done = self.run_download(site, "nickname")
        self.assertEqual(done.status, "done")
        self.assertFalse(old_file.exists())

    def test_cancelled_with_error_writes_list_of_remaining(self):
        stop = threading.Event()
        site = Site(
            profile_page("Автор", LINKS),
            {
                "/2026/01/15/111": "<html><body><h1>Пусто</h1></body></html>",
                "/2026/01/15/222": poem_page("Второй стих", ["Два"]),
                "/2026/01/15/333": poem_page("Третий стих", ["Три"]),
            },
        )

        def on_event(event: str, payload: dict) -> None:
            self.on_event(event, payload)
            if event == "poem" and payload["status"] == "error":
                stop.set()

        summary = stihi.download_poems(
            "nickname",
            self.base,
            fetch_once=site.fetch_once,
            stop_event=stop,
            on_event=on_event,
        )
        self.assertEqual(summary.status, "cancelled")
        self.assertEqual(len(summary.errors), 1)
        self.assertIsNotNone(summary.errors_file)
        text = summary.errors_file.read_text(encoding="utf-8")
        self.assertIn("не найден текст", text)
        self.assertEqual(text.count("загрузка остановлена"), 2)
        self.assertEqual(len(site.calls), 2)
        # Для ручного сохранения списка тоже хранится полный остаток.
        self.assertEqual(len(summary.missing), 3)
        self.assertIn("загрузка остановлена", summary.missing[1][2])

    def test_cancel_during_profile_fetch_raises_without_creating_files(self):
        stop = threading.Event()
        calls: list[str] = []

        def transport(url: str) -> bytes:
            calls.append(url)
            stop.set()
            return profile_page("Автор", LINKS).encode("windows-1251")

        with self.assertRaises(stihi.Cancelled):
            stihi.download_poems(
                "nickname",
                self.base,
                fetch_once=transport,
                stop_event=stop,
                on_event=self.on_event,
            )
        self.assertEqual(len(calls), 1)
        self.assertEqual(list(self.base.iterdir()), [])

    def test_http_429_stops_after_retries(self):
        site = Site(
            profile_page("Автор", LINKS),
            {
                "/2026/01/15/111": stihi.HttpError(429),
                "/2026/01/15/222": poem_page("Второй стих", ["Три"]),
                "/2026/01/15/333": poem_page("Третий стих", ["Четыре"]),
            },
        )
        summary = self.run_download(site, "nickname")
        self.assertEqual(summary.status, "blocked")
        self.assertEqual(len(site.calls), 1 + stihi.RETRIES)
        self.assertEqual(summary.saved, 0)
        notices = [p for e, p in self.events if e == "notice"]
        self.assertEqual(len(notices), stihi.RETRIES - 1)

    def test_http_403_and_503_stop_after_retries(self):
        for code in (403, 503):
            with self.subTest(code=code):
                self.events.clear()
                base = Path(self._tmp.name) / f"http{code}"
                base.mkdir()
                site = Site(
                    profile_page("Автор", LINKS),
                    {
                        "/2026/01/15/111": stihi.HttpError(code),
                        "/2026/01/15/222": poem_page("Второй стих", ["Три"]),
                        "/2026/01/15/333": poem_page("Третий стих", ["Четыре"]),
                    },
                )
                summary = stihi.download_poems(
                    "nickname", base, fetch_once=site.fetch_once, on_event=self.on_event
                )
                self.assertEqual(summary.status, "blocked")
                self.assertEqual(len(site.calls), 1 + stihi.RETRIES)
                self.assertEqual(summary.saved, 0)
                notices = [p for e, p in self.events if e == "notice"]
                self.assertEqual(len(notices), stihi.RETRIES - 1)

    def test_network_errors_stop_after_three_poems(self):
        links = LINKS + [
            ("/2026/01/15/444", "Четвёртый стих"),
            ("/2026/01/15/555", "Пятый стих"),
        ]
        site = Site(
            profile_page("Автор", links),
            {
                "/2026/01/15/111": ConnectionError("обрыв"),
                "/2026/01/15/222": ConnectionError("обрыв"),
                "/2026/01/15/333": ConnectionError("обрыв"),
                "/2026/01/15/444": poem_page("Четвёртый стих", ["Раз"]),
                "/2026/01/15/555": poem_page("Пятый стих", ["Два"]),
            },
        )
        summary = self.run_download(site, "nickname")
        self.assertEqual(summary.status, "network")
        self.assertEqual(len(summary.errors), 3)
        self.assertEqual(
            len(site.calls), 1 + 3 * stihi.RETRIES
        )
        self.assertEqual(len(summary.missing), 5)
        self.assertIsNotNone(summary.errors_file)
        text = summary.errors_file.read_text(encoding="utf-8")
        self.assertEqual(text.count("загрузка остановлена"), 2)

    def test_network_streak_resets_after_success(self):
        links = LINKS + [
            ("/2026/01/15/444", "Четвёртый стих"),
            ("/2026/01/15/555", "Пятый стих"),
        ]
        site = Site(
            profile_page("Автор", links),
            {
                "/2026/01/15/111": ConnectionError("обрыв"),
                "/2026/01/15/222": ConnectionError("обрыв"),
                "/2026/01/15/333": poem_page("Третий стих", ["Три"]),
                "/2026/01/15/444": ConnectionError("обрыв"),
                "/2026/01/15/555": ConnectionError("обрыв"),
            },
        )
        summary = self.run_download(site, "nickname")
        # Серия 2+успех+2 не останавливает загрузку: ошибки, а не network.
        self.assertEqual(summary.status, "errors")
        self.assertEqual(summary.saved, 1)
        self.assertEqual(len(summary.errors), 4)
        self.assertEqual(len(site.calls), 1 + 4 * stihi.RETRIES + 1)

    def test_cancel_after_first_poem(self):
        stop = threading.Event()
        site = Site(
            profile_page("Автор", LINKS),
            {
                "/2026/01/15/111": poem_page("Первый стих", ["Раз"]),
                "/2026/01/15/222": poem_page("Второй стих", ["Два"]),
                "/2026/01/15/333": poem_page("Третий стих", ["Три"]),
            },
        )

        def on_event(event: str, payload: dict) -> None:
            self.on_event(event, payload)
            if event == "poem" and payload["status"] == "saved":
                stop.set()

        summary = stihi.download_poems(
            "nickname",
            self.base,
            fetch_once=site.fetch_once,
            stop_event=stop,
            on_event=on_event,
        )
        self.assertEqual(summary.status, "cancelled")
        self.assertEqual(summary.saved, 1)
        self.assertEqual(len(site.calls), 2)

    def test_cancel_before_start(self):
        stop = threading.Event()
        stop.set()
        site = Site(profile_page("Автор", LINKS), {})
        with self.assertRaises(stihi.Cancelled):
            stihi.download_poems(
                "nickname",
                self.base,
                fetch_once=site.fetch_once,
                stop_event=stop,
                on_event=self.on_event,
            )
        self.assertEqual(site.calls, [])

    def test_empty_profile_keeps_old_errors_file(self):
        old_file = stihi.save_errors_list(
            self.base / "poems nickname",
            "Автор",
            [("Старый стих", "https://stihi.ru/2026/01/15/999", "обрыв")],
        )
        self.assertTrue(old_file.is_file())
        site = Site("<html><body><h1>Автор</h1></body></html>", {})
        summary = self.run_download(site, "nickname")
        self.assertEqual(summary.status, "empty")
        self.assertTrue(summary.message)
        self.assertEqual(summary.saved, 0)
        self.assertIsNone(summary.errors_file)
        self.assertTrue(old_file.exists())
        self.assertIn("Старый стих", old_file.read_text(encoding="utf-8"))

    def test_failed_stale_errors_file_removal_is_reported(self):
        site = Site(
            profile_page("Автор", LINKS[:1]),
            {"/2026/01/15/111": poem_page("Первый стих", ["Раз"])},
        )
        with mock.patch.object(stihi, "remove_errors_list", return_value=False):
            summary = self.run_download(site, "nickname")
        self.assertEqual(summary.status, "done")
        self.assertTrue(summary.auto_save_failed)
        view = stihi.describe_summary(summary)
        self.assertIn(stihi.AUTO_FILE_WARNING, "\n".join(view.log_lines))

    def test_state_does_not_leak_between_runs(self):
        site = Site(
            profile_page("Автор", LINKS[:1]),
            {"/2026/01/15/111": stihi.HttpError(429)},
        )
        first = self.run_download(site, "nickname")
        self.assertEqual(first.status, "blocked")
        # Второй запуск начинается со свежим состоянием и спокойно качает.
        site.poems["/2026/01/15/111"] = poem_page("Первый стих", ["Раз"])
        second = self.run_download(site, "nickname")
        self.assertEqual(second.status, "done")
        self.assertEqual(second.saved, 1)

    def test_profile_captcha_raises_site_blocked(self):
        site = Site("<html><body>Подтвердите, что вы не робот</body></html>", {})
        with self.assertRaises(stihi.SiteBlockedError) as ctx:
            self.run_download(site, "nickname")
        self.assertIn("проверку", str(ctx.exception))

    def test_empty_text_block_page_variants(self):
        variants = {
            "vy-ne-robot-h1": "<html><body><h1>Вы не робот</h1>"
            '<div class="text"></div></body></html>',
            "code-from-picture-h1": "<html><body><h1>Введите код с картинки</h1>"
            '<div class="text"></div></body></html>',
            "bare-kapcha-body": "<html><body>Капча</body></html>",
            "symbols-from-picture-body": (
                "<html><body>Введите символы с картинки</body></html>"
            ),
        }
        for name, page in variants.items():
            with self.subTest(name=name):
                base = Path(self._tmp.name) / name
                base.mkdir()
                site = Site(
                    profile_page("Автор", LINKS),
                    {
                        "/2026/01/15/111": page,
                        "/2026/01/15/222": poem_page("Второй стих", ["Три"]),
                        "/2026/01/15/333": poem_page("Третий стих", ["Четыре"]),
                    },
                )
                summary = stihi.download_poems(
                    "nickname",
                    base,
                    fetch_once=site.fetch_once,
                    on_event=self.on_event,
                )
                self.assertEqual(summary.status, "blocked")
                self.assertEqual(summary.saved, 0)
                self.assertEqual(len(site.calls), 2)
                self.assertFalse((base / "poems nickname").exists())

    def test_profile_block_page_variants_raise_site_blocked(self):
        pages = [
            "<html><body><h1>Вы не робот</h1></body></html>",
            "<html><body>Введите код с картинки</body></html>",
            "<html><body>Капча</body></html>",
        ]
        for index, page in enumerate(pages):
            with self.subTest(index=index):
                site = Site(page, {})
                with self.assertRaises(stihi.SiteBlockedError):
                    self.run_download(site, "nickname")
                self.assertEqual(len(site.calls), 1)

    def test_safe_folder_name_keeps_results_inside_base(self):
        for nick in ("../escape", "..\\..\\escape", "C:\\Windows\\evil", "a/b:c*?"):
            with self.subTest(nick=nick):
                name = stihi.safe_folder_name(nick)
                self.assertTrue(name.startswith("poems "))
                for bad in '/\\:*?"<>|':
                    self.assertNotIn(bad, name)
        self.assertEqual(stihi.safe_folder_name(""), "poems author")
        site = Site(
            profile_page("Автор", [("/2026/01/15/111", "Стих")]),
            {"/2026/01/15/111": poem_page("Стих", ["Раз"])},
        )
        summary = self.run_download(site, "../escape")
        self.assertEqual(summary.status, "done")
        self.assertEqual(summary.folder.resolve().parent, self.base.resolve())

    def test_errors_file_write_failure_is_reported(self):
        site = Site(
            profile_page("Автор", LINKS),
            {
                "/2026/01/15/111": poem_page("Первый стих", ["Раз"]),
                "/2026/01/15/222": "<html><body><h1>Пусто</h1></body></html>",
                "/2026/01/15/333": poem_page("Третий стих", ["Три"]),
            },
        )
        with mock.patch.object(
            stihi, "write_errors_file", side_effect=OSError("нет места")
        ):
            summary = self.run_download(site, "nickname")
        self.assertEqual(summary.status, "errors")
        self.assertIsNone(summary.errors_file)
        self.assertTrue(summary.auto_save_failed)
        view = stihi.describe_summary(summary)
        self.assertIn(stihi.AUTO_FILE_WARNING, "\n".join(view.log_lines))

    def test_fetcher_instances_are_independent(self):
        a = stihi.Fetcher()
        a.slow_down()
        self.assertGreater(a.delay_multiplier, 1.0)
        b = stihi.Fetcher()
        self.assertEqual(b.delay_multiplier, 1.0)
        self.assertEqual(b.blocked_streak, 0)
        self.assertEqual(b.network_streak, 0)


class TestFetcher(unittest.TestCase):
    def test_sleep_is_interrupted_by_stop_event(self):
        stop = threading.Event()
        fetcher = stihi.Fetcher(stop_event=stop)
        timer = threading.Timer(0.05, stop.set)
        timer.start()
        try:
            started = time.monotonic()
            with self.assertRaises(stihi.Cancelled):
                fetcher.sleep(5.0)
            self.assertLess(time.monotonic() - started, 2.0)
        finally:
            timer.cancel()

    def test_stop_during_transport_cancels_without_retry(self):
        stop = threading.Event()
        calls: list[str] = []

        def transport(url: str) -> bytes:
            calls.append(url)
            stop.set()
            return b"ok"

        fetcher = stihi.Fetcher(fetch_once=transport, stop_event=stop)
        with self.assertRaises(stihi.Cancelled):
            fetcher.fetch(stihi.BASE_URL + "/2026/01/15/1")
        self.assertEqual(len(calls), 1)

    def test_fetch_curl_kills_child_and_removes_temp_on_ctrl_c(self):
        class FakeProc:
            def __init__(self):
                self.killed = False
                self.returncode = 0

            def poll(self):
                return None

            def kill(self):
                self.killed = True

            def communicate(self, timeout=None):
                return ("", "")

        with tempfile.TemporaryDirectory() as tmp:
            fd, tmp_path = tempfile.mkstemp(dir=tmp, suffix=".html")
            fake = FakeProc()
            with mock.patch.object(stihi, "_cookie_file", str(Path(tmp) / "cookies.txt")), \
                 mock.patch.object(stihi.tempfile, "mkstemp", return_value=(fd, tmp_path)), \
                 mock.patch.object(stihi.subprocess, "Popen", return_value=fake) as popen, \
                 mock.patch.object(stihi.time, "sleep", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    stihi._fetch_curl(stihi.BASE_URL + "/2026/01/15/1")
            self.assertTrue(fake.killed)
            self.assertFalse(Path(tmp_path).exists())
            if sys.platform == "win32":
                flags = popen.call_args.kwargs.get("creationflags", 0)
                self.assertTrue(flags & subprocess.CREATE_NO_WINDOW)

    def test_429_pauses_and_slowdown(self):
        calls: list[str] = []
        notices: list[str] = []
        sleeps: list[float] = []

        def transport(url: str) -> bytes:
            calls.append(url)
            raise stihi.HttpError(429)

        def fake_sleep(self, seconds):
            sleeps.append(seconds)

        with mock.patch.object(stihi.Fetcher, "sleep", fake_sleep):
            fetcher = stihi.Fetcher(fetch_once=transport, notify=notices.append)
            with self.assertRaises(stihi.SiteBlockedError):
                fetcher.fetch(stihi.BASE_URL + "/2026/01/15/1")
        self.assertEqual(len(calls), stihi.RETRIES)
        self.assertEqual(sleeps, [10, 20, 30])
        self.assertEqual(len(notices), stihi.RETRIES - 1)
        self.assertEqual(fetcher.blocked_streak, 1)
        self.assertAlmostEqual(fetcher.delay_multiplier, 1.5 ** 3)
        for _ in range(10):
            fetcher.slow_down()
        self.assertEqual(fetcher.delay_multiplier, 4.0)

    def test_non_block_http_error_retries_then_raises(self):
        sleep_patcher = mock.patch.object(stihi.Fetcher, "sleep", return_value=None)
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)
        calls: list[str] = []

        def transport(url: str) -> bytes:
            calls.append(url)
            raise stihi.HttpError(500)

        fetcher = stihi.Fetcher(fetch_once=transport)
        with self.assertRaises(RuntimeError) as ctx:
            fetcher.fetch(stihi.BASE_URL + "/2026/01/15/1")
        self.assertNotIsInstance(ctx.exception, stihi.SiteBlockedError)
        self.assertEqual(len(calls), stihi.RETRIES)
        self.assertEqual(fetcher.blocked_streak, 0)


class TestPagination(unittest.TestCase):
    def test_pagination_50_50_3(self):
        def entries(start: int, count: int):
            return [
                (f"/2026/01/15/{n}", f"Стих {n}") for n in range(start, start + count)
            ]

        base = "https://stihi.ru/avtor/nickname"
        pages = {
            base: profile_page("Автор", entries(1, 50)),
            base + "&s=50": profile_page("Автор", entries(51, 50)),
            base + "&s=100": profile_page("Автор", entries(101, 3)),
        }
        calls: list[str] = []

        def transport(url: str) -> bytes:
            calls.append(url)
            return pages[url].encode("windows-1251")

        author, poems = stihi.load_poem_list(
            "nickname", stihi.Fetcher(fetch_once=transport)
        )
        self.assertEqual(author, "Автор")
        self.assertEqual(len(poems), 103)
        self.assertEqual(len({href for href, _ in poems}), 103)
        self.assertEqual(calls, [base, base + "&s=50", base + "&s=100"])

    def test_block_page_on_second_profile_page_raises_site_blocked(self):
        first = [(f"/2026/01/15/{n}", f"Стих {n}") for n in range(1, 51)]
        base = "https://stihi.ru/avtor/nickname"
        pages = {
            base: profile_page("Автор", first),
            base + "&s=50": "<html><body>Капча</body></html>",
        }
        calls: list[str] = []

        def transport(url: str) -> bytes:
            calls.append(url)
            return pages[url].encode("windows-1251")

        with self.assertRaises(stihi.SiteBlockedError):
            stihi.load_poem_list(
                "nickname", stihi.Fetcher(fetch_once=transport)
            )
        self.assertEqual(calls, [base, base + "&s=50"])

    def test_duplicate_links_are_deduplicated(self):
        first = [
            (f"/2026/01/15/{n}", f"Стих {n}") for n in range(1, 51)
        ]
        base = "https://stihi.ru/avtor/nickname"
        pages = {
            base: profile_page("Автор", first),
            base + "&s=50": profile_page("Автор", first),
        }
        calls: list[str] = []

        def transport(url: str) -> bytes:
            calls.append(url)
            return pages[url].encode("windows-1251")

        _, poems = stihi.load_poem_list(
            "nickname", stihi.Fetcher(fetch_once=transport)
        )
        self.assertEqual(len(poems), 50)
        self.assertEqual(calls, [base, base + "&s=50"])

        dup_page = profile_page(
            "Автор",
            [
                ("/2026/01/15/1", "Стих 1"),
                ("/2026/01/15/2", "Стих 2"),
                ("/2026/01/15/1", "Стих 1"),
            ],
        )
        _, poems_one = stihi.load_poem_list(
            "nickname",
            stihi.Fetcher(fetch_once=lambda url: dup_page.encode("windows-1251")),
        )
        self.assertEqual(len(poems_one), 2)


class TestHelpers(unittest.TestCase):
    def test_errors_text_and_auto_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            folder = base / "poems nickname"
            errors = [
                ("Стих 1", "https://stihi.ru/2026/01/15/111", "обрыв связи"),
            ]
            text = stihi.format_errors_text(folder, "Автор Тест", errors)
            self.assertIn("Автор Тест", text)
            self.assertIn("Стих 1 — https://stihi.ru/2026/01/15/111 — обрыв связи", text)
            path = stihi.save_errors_list(folder, "Автор Тест", errors)
            self.assertEqual(path, base / "poems nickname — не скачанные.txt")
            self.assertTrue(path.is_file())
            self.assertIn("обрыв связи", path.read_text(encoding="utf-8"))
            raw = path.read_bytes()
            self.assertIn(b"\r\n", raw)
            self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
            # Успешная загрузка без ошибок убирает старый файл.
            self.assertIsNone(stihi.save_errors_list(folder, "Автор Тест", []))
            self.assertFalse(path.exists())

    def test_errors_list_without_errors_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "poems nickname"
            self.assertIsNone(stihi.save_errors_list(folder, "Автор", []))

    def test_settings_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "StihiParser" / "settings.json"
            self.assertEqual(stihi.load_settings(path), {})
            data = {"last_nick": "nickname", "last_folder": tmp}
            stihi.save_settings(path, data)
            self.assertEqual(stihi.load_settings(path), data)
            path.write_text("{битый json", encoding="utf-8")
            self.assertEqual(stihi.load_settings(path), {})
            path.write_text("[1, 2]", encoding="utf-8")
            self.assertEqual(stihi.load_settings(path), {})


class TestHelpersMore(unittest.TestCase):
    def test_errors_file_write_is_atomic(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "poems nickname — не скачанные.txt"
            stihi.write_errors_file(target, "старый")
            with mock.patch.object(
                stihi.os, "replace", side_effect=OSError("нет места")
            ):
                with self.assertRaises(OSError):
                    stihi.write_errors_file(target, "новый")
            self.assertEqual(target.read_text(encoding="utf-8"), "старый")
            self.assertEqual(list(Path(tmp).glob("*.part")), [])
            stihi.write_errors_file(target, "новый")
            self.assertEqual(target.read_text(encoding="utf-8"), "новый")
            self.assertEqual(list(Path(tmp).glob("*.part")), [])

    def test_save_errors_dialog_uses_full_missing_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            app = object.__new__(stihi.StihiApp)
            app.root = None
            app.author = "Автор Тест"
            app.folder = base / "poems nickname"
            app.base_dir = base
            app.errors = [
                ("Упавший стих", "https://stihi.ru/2026/01/15/111", "обрыв")
            ]
            app.missing = [
                ("Упавший стих", "https://stihi.ru/2026/01/15/111", "обрыв"),
                ("Остаток", "https://stihi.ru/2026/01/15/222", "загрузка остановлена"),
            ]
            logs: list[str] = []
            statuses: list[tuple[str, str]] = []
            app._append_log = logs.append
            app._set_status = lambda text, kind="normal": statuses.append((text, kind))
            target = base / "мой список.txt"
            with mock.patch.object(
                stihi.filedialog, "asksaveasfilename", return_value=str(target)
            ):
                stihi.StihiApp.save_errors_dialog(app)
            text = target.read_text(encoding="utf-8")
            self.assertIn("Упавший стих", text)
            self.assertIn("Остаток", text)
            self.assertIn("загрузка остановлена", text)
            self.assertTrue(logs)
            self.assertTrue(statuses)

    def test_describe_summary_done(self):
        summary = stihi.DownloadSummary(
            status="done", saved=2, skipped=1, total=3, message="Готово."
        )
        view = stihi.describe_summary(summary)
        self.assertEqual(view.status_kind, "ok")
        self.assertEqual(
            view.status_text, "Готово: сохранено 2, уже было 1, ошибок 0."
        )
        self.assertEqual(view.log_lines[-1], view.status_text)

    def test_describe_summary_errors_reports_file_and_failure(self):
        err_file = Path("C:/base/poems nickname — не скачанные.txt")
        summary = stihi.DownloadSummary(
            status="errors",
            saved=1,
            skipped=1,
            errors=[("Стих", "https://stihi.ru/2026/01/15/222", "обрыв")],
            message="Часть стихов не скачалась.",
            errors_file=err_file,
            auto_save_failed=True,
        )
        view = stihi.describe_summary(summary)
        self.assertEqual(view.status_kind, "error")
        self.assertIn("Готово с ошибками", view.status_text)
        log = "\n".join(view.log_lines)
        self.assertIn("Часть стихов не скачалась.", log)
        self.assertIn(str(err_file), log)
        self.assertIn(stihi.AUTO_FILE_WARNING, log)

    def test_describe_summary_blocked_and_network(self):
        for status, message in (
            ("blocked", stihi.BLOCKED_MESSAGE),
            ("network", stihi.NETWORK_MESSAGE),
        ):
            with self.subTest(status=status):
                summary = stihi.DownloadSummary(
                    status=status,
                    errors=[("Стих", "https://stihi.ru/2026/01/15/111", "ошибка")],
                    message=message,
                    auto_save_failed=True,
                )
                view = stihi.describe_summary(summary)
                self.assertEqual(view.status_kind, "error")
                self.assertEqual(view.status_text, message)
                log = "\n".join(view.log_lines)
                self.assertIn("Остановлено:", log)
                self.assertIn(message, log)
                self.assertIn(stihi.AUTO_FILE_WARNING, log)

    def test_reset_folder_returns_to_program_dir(self):
        app = object.__new__(stihi.StihiApp)
        app.running = False
        app.base_dir = Path("C:/some/other")

        class FakeVar:
            def __init__(self):
                self.value = ""

            def set(self, value):
                self.value = value

            def get(self):
                return self.value

        app.folder_var = FakeVar()
        saved: list[int] = []
        app._save_settings = lambda: saved.append(1)
        program_dir = Path("C:/Program Files/Stihi")
        with mock.patch.object(stihi, "script_dir", return_value=program_dir):
            stihi.StihiApp.reset_folder(app)
        self.assertEqual(app.base_dir, program_dir)
        self.assertEqual(app.folder_var.get(), str(program_dir))
        self.assertEqual(saved, [1])
        # Во время загрузки кнопка ничего не меняет.
        app.running = True
        app.base_dir = Path("C:/some/other")
        with mock.patch.object(stihi, "script_dir", return_value=program_dir):
            stihi.StihiApp.reset_folder(app)
        self.assertEqual(app.base_dir, Path("C:/some/other"))
        self.assertEqual(saved, [1])

    def test_describe_summary_cancelled_and_empty(self):
        summary = stihi.DownloadSummary(
            status="cancelled", message=stihi.CANCELLED_MESSAGE
        )
        view = stihi.describe_summary(summary)
        self.assertEqual(view.status_kind, "normal")
        self.assertEqual(view.status_text, "Загрузка остановлена.")
        self.assertIn(stihi.CANCELLED_MESSAGE, view.log_lines)

        empty = stihi.DownloadSummary(status="empty", message="Ничего нет.")
        view_empty = stihi.describe_summary(empty)
        self.assertEqual(view_empty.status_kind, "error")
        self.assertEqual(view_empty.log_lines, ["Ничего нет."])


class TestMain(unittest.TestCase):
    def test_version_and_help(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(stihi.main(["--version"]), 0)
        self.assertIn("1.1.1", buf.getvalue())

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(stihi.main(["--help"]), 0)
        self.assertIn("--console", buf.getvalue())
        self.assertIn("Stihi Parser", buf.getvalue())

    def test_unknown_argument(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(stihi.main(["--bogus"]), 2)
        self.assertIn("Неизвестный", buf.getvalue())

    def test_console_invalid_input_reports_error_without_request(self):
        buf = io.StringIO()
        with mock.patch.object(
            stihi, "input", lambda prompt="": "http://[::1/avtor/nickname"
        ), mock.patch.object(stihi, "download_poems") as download, \
                contextlib.redirect_stdout(buf):
            self.assertEqual(stihi.console_main(), 1)
        self.assertIn("Не получилось понять", buf.getvalue())
        download.assert_not_called()

    def test_console_flag_uses_console_entry(self):
        with mock.patch.object(stihi, "console_entry", return_value=7) as entry:
            self.assertEqual(stihi.main(["--console"]), 7)
        entry.assert_called_once_with()

    def test_cli_alias_uses_console_entry(self):
        with mock.patch.object(stihi, "console_entry", return_value=7) as entry:
            self.assertEqual(stihi.main(["--cli"]), 7)
        entry.assert_called_once_with()

    def test_default_uses_gui(self):
        with mock.patch.object(stihi, "run_gui", return_value=5) as gui:
            self.assertEqual(stihi.main([]), 5)
        gui.assert_called_once_with()

    def test_windowed_exe_console_without_stdin_shows_message(self):
        with mock.patch.object(stihi.sys, "stdin", None), \
             mock.patch.object(stihi, "_info") as info, \
             mock.patch.object(stihi, "console_entry") as entry:
            self.assertEqual(stihi.main(["--console"]), 0)
        info.assert_called_once_with(stihi.CONSOLE_UNAVAILABLE_TEXT)
        entry.assert_not_called()

    def test_fallback_without_tk_uses_console_entry(self):
        with mock.patch.object(stihi, "tk", None), \
             mock.patch.object(stihi, "_out"), \
             mock.patch.object(stihi, "console_entry", return_value=3) as entry:
            self.assertEqual(stihi.main([]), 3)
        entry.assert_called_once_with()

    def test_fallback_without_tk_and_stdin_returns_error(self):
        with mock.patch.object(stihi, "tk", None), \
             mock.patch.object(stihi, "_out"), \
             mock.patch.object(stihi.sys, "stdin", None), \
             mock.patch.object(stihi, "console_entry") as entry:
            self.assertEqual(stihi.main([]), 1)
        entry.assert_not_called()

    def test_console_entry_pauses_at_end(self):
        with mock.patch.object(stihi, "console_main", return_value=4), \
             mock.patch.object(stihi, "pause_before_close") as pause:
            self.assertEqual(stihi.console_entry(), 4)
        pause.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
