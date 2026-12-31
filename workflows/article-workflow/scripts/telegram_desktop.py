"""Проверяет адресата, черновик и опубликованный текст через Telegram Desktop на macOS."""

import argparse
import ctypes
from datetime import datetime, timezone
try:
    from fcntl import flock, LOCK_EX, LOCK_NB
except ImportError:  # Windows
    import msvcrt

    LOCK_EX = LOCK_NB = 0

    def flock(stream, _flags):
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise BlockingIOError(exc.errno, exc.strerror) from exc
import json
from pathlib import Path
import re
import subprocess
import sys

from run import CONFIG, RUNS, TARGET, log_event, read, ready, refresh_report, save, verify_publication


class Blocked(ValueError):
    """В Telegram пока недостаточно данных для подтверждения."""


CHAT = CONFIG["telegram_chat_name"]
SENT = re.compile(r"Отправлено в \d{1,2}:\d{2}")
DIRECTION_MARKS = str.maketrans("", "", "\u200e\u200f\u2066\u2067\u2068\u2069")


def chat_title(title):
    return re.sub(r"\s+[–—-]\s+\([\d\s]+\)$", "", title.translate(DIRECTION_MARKS)).strip()


def existing_post(labels, article):
    matches = []
    for label in labels:
        lines = label.splitlines()
        # Telegram Desktop prefixes own messages with the date and «Меня».
        if len(lines) < 4 or lines[1] != "Меня" or not SENT.fullmatch(lines[-1]):
            continue
        observed = "\n".join(lines[2:-1])
        if observed == article:
            matches.append((observed, lines[-1]))
    if len(matches) > 1:
        raise Blocked("В истории несколько одинаковых постов. Уточни, какой относится к этому запуску.")
    return matches[0] if matches else None


class Desktop:
    """Читает доступные элементы окна через штатный API macOS."""

    def __init__(self):
        if sys.platform != "darwin":
            raise Blocked("Проверка Telegram Desktop поддерживается на macOS.")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ax = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        p = ctypes.c_void_p
        n = ctypes.c_long

        def bind(library, name, args, result):
            function = getattr(library, name)
            function.argtypes, function.restype = args, result
            return function

        self.release = bind(cf, "CFRelease", [p], None)
        self.string = bind(cf, "CFStringCreateWithCString", [p, ctypes.c_char_p, ctypes.c_uint32], p)
        self.string_read = bind(cf, "CFStringGetCString", [p, p, n, ctypes.c_uint32], ctypes.c_bool)
        self.string_size = bind(cf, "CFStringGetLength", [p], n)
        self.type_id = bind(cf, "CFGetTypeID", [p], ctypes.c_ulong)
        self.string_type = bind(cf, "CFStringGetTypeID", [], ctypes.c_ulong)()
        self.array_len = bind(cf, "CFArrayGetCount", [p], n)
        self.array_get = bind(cf, "CFArrayGetValueAtIndex", [p, n], p)
        self.copy = bind(ax, "AXUIElementCopyAttributeValue", [p, p, ctypes.POINTER(p)], ctypes.c_int)
        trusted = bind(ax, "AXIsProcessTrusted", [], ctypes.c_bool)
        if not trusted():
            raise Blocked("macOS не разрешает читать интерфейс Telegram через Универсальный доступ.")
        processes = subprocess.run(["pgrep", "-x", "Telegram"], capture_output=True, text=True, timeout=5)
        ids = processes.stdout.split()
        if len(ids) != 1:
            raise Blocked("Открой авторизованный Telegram Desktop.")
        application = bind(ax, "AXUIElementCreateApplication", [ctypes.c_int], p)
        self.app = application(int(ids[0]))
        self.references = [self.app]
        timeout = bind(ax, "AXUIElementSetMessagingTimeout", [p, ctypes.c_float], ctypes.c_int)
        timeout(self.app, 2)

    def close(self):
        for reference in reversed(self.references):
            self.release(reference)

    def attribute(self, element, name):
        key = self.string(None, name.encode(), 0x08000100)
        value = ctypes.c_void_p()
        try:
            if self.copy(element, key, ctypes.byref(value)) != 0 or not value.value:
                return None
            self.references.append(value.value)
            return value.value
        finally:
            self.release(key)

    def text(self, element, name):
        value = self.attribute(element, name)
        if not value or self.type_id(value) != self.string_type:
            return ""
        buffer = ctypes.create_string_buffer(4 * self.string_size(value) + 1)
        if self.string_read(value, buffer, len(buffer), 0x08000100):
            return buffer.value.decode()
        return ""

    def elements(self, element, name="AXChildren"):
        value = self.attribute(element, name)
        return [self.array_get(value, i) for i in range(self.array_len(value))] if value else []

    def window(self):
        matching = [
            window for window in self.elements(self.app, "AXWindows")
            if chat_title(self.text(window, "AXTitle")) == CHAT
        ]
        if len(matching) != 1:
            raise Blocked(f"Открой единственное окно «{CHAT}» в Telegram по подтверждённому ID {TARGET}.")
        return matching[0]

    def draft(self):
        focused_window = self.attribute(self.app, "AXFocusedWindow")
        if not focused_window or chat_title(self.text(focused_window, "AXTitle")) != CHAT:
            raise Blocked(f"Активируй окно группы «{CHAT}».")
        editor = self.attribute(self.app, "AXFocusedUIElement")
        if not editor or self.text(editor, "AXRole") != "AXTextArea" or not self.text(editor, "AXTitle").startswith("Сообщение"):
            raise Blocked("Поставь курсор в поле сообщения в подтверждённом окне.")
        return self.text(editor, "AXValue")

    def labels(self, window):
        for item in self.elements(window):
            if self.text(item, "AXTitle") == "Сообщения":
                return [
                    self.text(message, "AXTitle") for message in self.elements(item)
                    if self.text(message, "AXRole") == "AXStaticText"
                ]
        raise Blocked("Не удалось прочитать историю подтверждённой группы.")


def capture(run, action, desktop):
    window = desktop.window()
    if action == "group":
        return f"Открыта группа «{CHAT}», настроенный ID {TARGET}."
    _, article, _ = ready(run)
    found = existing_post(desktop.labels(window), article)
    attempt = run / "sending.json"
    if action == "draft":
        if attempt.exists() or (run / "publication.json").exists() or found:
            raise Blocked("Есть следы отправки или совпадающий пост. Сначала выполни history.")
        observed_draft = desktop.draft()
        if observed_draft != article:
            raise ValueError("Текст поля ввода отличается от утверждённой статьи.")
        with attempt.open("x", encoding="utf-8") as file:
            json.dump({"chat_id": TARGET, "chat_name": CHAT, "client": "Telegram Desktop",
                       "started_at": datetime.now(timezone.utc).isoformat()}, file, ensure_ascii=False)
        return "Текст поля ввода совпал со статьёй. Попытка записана. Теперь можно один раз нажать «Отправить» в подтверждённом окне."
    if not attempt.is_file():
        raise Blocked("Нет записи попытки отправки. Сначала выполни draft.")
    previous = json.loads(read(attempt))
    if previous.get("chat_id") != TARGET or previous.get("chat_name") != CHAT:
        raise ValueError("Попытка отправки записана для другой группы.")
    if not found:
        raise Blocked("Совпадающий отправленный пост в видимой истории не найден. Прокрути историю к сообщению и повтори history.")
    text, message_status = found
    if (run / "publication.json").is_file():
        saved = json.loads(read(run / "publication.json"))
        if saved.get("observed_text") != text or (
            saved.get("message_status_in_client") and saved["message_status_in_client"] != message_status
        ):
            raise ValueError("Сообщение в истории отличается от сохранённого подтверждения.")
    save(run / "publication.json", json.dumps({
        "chat_id": TARGET, "chat_name": CHAT, "evidence_type": "desktop_history",
        "observed_at": datetime.now(timezone.utc).isoformat(), "observed_text": text,
        "message_status_in_client": message_status,
    }, ensure_ascii=False, indent=2) + "\n")
    verify_publication(run)
    return f"Текст совпал с сообщением в группе «{CHAT}». {message_status}."


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("group", "draft", "history"))
    parser.add_argument("run", nargs="?", type=Path)
    args = parser.parse_args()
    run = args.run.resolve() if args.run else None
    if args.action != "group" and (not run or run.parent != RUNS or not (run / "topic.txt").is_file()):
        parser.error("Укажи папку запуска внутри runs/.")
    if args.action == "group" and run:
        parser.error("Для проверки группы папка запуска не нужна.")
    desktop = None
    try:
        desktop = Desktop()
        if run:
            with (run / ".telegram.lock").open("a", encoding="utf-8") as lock:
                flock(lock, LOCK_EX | LOCK_NB)
                result = capture(run, args.action, desktop)
            log_event(run, "telegram", "verified" if args.action == "history" else "started", result)
        else:
            result = capture(None, args.action, desktop)
        print(result)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        state = "blocked" if isinstance(error, (Blocked, BlockingIOError)) else "failed"
        if run:
            log_event(run, "telegram", state, str(error))
        print(str(error), file=sys.stderr)
        return 2 if state == "blocked" else 1
    finally:
        if desktop:
            desktop.close()
        if run:
            refresh_report()
    return 0


if __name__ == "__main__":
    sys.exit(main())
