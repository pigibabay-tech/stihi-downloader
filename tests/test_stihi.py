# -*- coding: utf-8 -*-
"""Автотесты Stihi Parser: разбор синтетических страниц, имена файлов,
докачка, остановка при ограничениях и отмена (без сети и без tkinter).

Запуск из корня проекта:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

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
            ("stihi.ru/avtor/nickname?x=1", "nickname"),
            ("/avtor/%D0%B0%D0%B2%D1%82%D0%BE%D1%80", "автор"),
            ("https://stihi.ru/2026/01/15/1", ""),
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

    def test_empty_profile(self):
        site = Site("<html><body><h1>Автор</h1></body></html>", {})
        summary = self.run_download(site, "nickname")
        self.assertEqual(summary.status, "empty")
        self.assertTrue(summary.message)
        self.assertEqual(summary.saved, 0)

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
        with self.assertRaises(stihi.SiteBlockedError):
            self.run_download(site, "nickname")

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


if __name__ == "__main__":
    unittest.main()
