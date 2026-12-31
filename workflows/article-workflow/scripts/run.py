"""Готовит проверенную статью и сверяет подтверждение публикации."""

import argparse
from datetime import datetime, timezone
try:
    from fcntl import flock, LOCK_EX
except ImportError:  # Windows
    import msvcrt

    LOCK_EX = 0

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
import tempfile
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((ROOT / "workflow.json").read_text(encoding="utf-8"))
RUNS = ROOT / "runs"
WORD = re.compile(r"[^\W_]+(?:[-‑’'][^\W_]+)*")
TARGET = CONFIG["telegram_chat_id"]


def read(path):
    return path.read_text(encoding="utf-8")


def save(path, text):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def log_event(run, stage, status, detail=""):
    event = {
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stage": stage,
        "status": status,
        "detail": detail,
    }
    with (run / "events.jsonl").open("a", encoding="utf-8") as stream:
        flock(stream, LOCK_EX)
        stream.write(json.dumps(event, ensure_ascii=False) + "\n")


def sources(text):
    items = json.loads(text)
    if not isinstance(items, list) or not 2 <= len(items) <= 5:
        raise ValueError("Нужно от двух до пяти источников.")
    hosts = set()
    for item in items:
        if not isinstance(item, dict) or any(
            not isinstance(item.get(key), str) or not item[key].strip()
            for key in ("url", "title", "reason", "facts")
        ):
            raise ValueError("Для каждого источника нужны url, title, reason и facts.")
        url = urlsplit(item["url"])
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError(f"Недопустимый URL источника {item['url']}.")
        hosts.add(url.hostname.removeprefix("www."))
    if len(hosts) != len(items):
        raise ValueError("Выбери источники с разных сайтов.")
    return items


def check_length(article):
    count = len(WORD.findall(article))
    if not CONFIG["min_words"] <= count <= CONFIG["max_words"]:
        raise ValueError(f"Длина статьи {count} слов. Требуется 150–200.")
    return count


def ready(run):
    items = sources(read(run / "sources.json"))
    article = read(run / "article.txt").strip()
    count = check_length(article)
    review = json.loads(read(run / "review.json"))
    if not isinstance(review, dict) or review.get("passed") is not True:
        raise ValueError("Редакционная проверка не пройдена.")
    if read(run / "candidate.txt").strip() != article:
        raise ValueError("Статья изменилась после редакционной проверки.")
    return items, article, count


def verify_publication(run):
    items, article, count = ready(run)
    receipt = json.loads(read(run / "publication.json"))
    if receipt.get("chat_id") != TARGET:
        raise ValueError("Публикация подтверждена в другом чате.")
    history_clients = {"desktop_history": "Telegram Desktop", "web_history": "Telegram Web"}
    client = history_clients.get(receipt.get("evidence_type"))
    if client is None:
        raise ValueError("Нужно подтверждение из истории Telegram.")
    attempt = json.loads(read(run / "sending.json"))
    chat_name = receipt.get("chat_name")
    if not chat_name or attempt.get("chat_id") != TARGET or attempt.get("chat_name") != chat_name:
        raise ValueError("Чат в истории Telegram не совпадает с чатом отправки.")
    observed_at_text = receipt.get("observed_at")
    sent_at_text = attempt.get("started_at")
    if not isinstance(observed_at_text, str) or not isinstance(sent_at_text, str):
        raise ValueError("Нужно время отправки и проверки в формате ISO 8601.")
    observed_at = datetime.fromisoformat(observed_at_text)
    sent_at = datetime.fromisoformat(sent_at_text)
    if observed_at.tzinfo is None or sent_at.tzinfo is None:
        raise ValueError("Время отправки и проверки должно содержать часовой пояс.")
    if observed_at < sent_at:
        raise ValueError("Подтверждение из истории предшествует отправке.")
    evidence = f"Сообщение прочитано в истории чата «{chat_name}» в {client}."
    if receipt.get("observed_text", "").strip() != article:
        raise ValueError("Опубликованный текст отличается от проверенной статьи.")
    links = "\n".join(f"- {item['url']}" for item in items)
    mode = json.loads(read(run / "review.json")).get("mode")
    note = f"\n\n{mode}" if mode else ""
    save(run / "SUMMARY.md", f"Опубликовано. {count} слов.\n\n{evidence}{note}\n\nИсточники\n\n{links}\n")
    print(read(run / "SUMMARY.md").strip())


def refresh_report():
    report = ROOT.parents[1] / "workflow-reports" / "build.py"
    if report.is_file():
        try:
            subprocess.run([sys.executable, "-B", str(report), "--quiet"], check=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Журнал прогонов не обновлён. {exc}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start")
    start.add_argument("topic")
    start.add_argument("--queue-id")
    for action in ("resume", "check", "verify"):
        command = commands.add_parser(action)
        command.add_argument("run", type=Path)
    note = commands.add_parser("note")
    note.add_argument("run", type=Path)
    note.add_argument("status", choices=("started", "blocked", "failed"))
    note.add_argument("detail")
    args = parser.parse_args()
    if args.command == "start":
        topic = args.topic.strip()
        if not topic:
            parser.error("Нужна тема статьи.")
        RUNS.mkdir(exist_ok=True)
        if args.queue_id:
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", args.queue_id):
                parser.error("Недопустимый ID задачи очереди.")
            run = RUNS / f"queue-{args.queue_id}"
            run.mkdir(exist_ok=True)
        else:
            run = Path(tempfile.mkdtemp(prefix="run-", dir=RUNS))
        topic_path = run / "topic.txt"
        if topic_path.exists() and read(topic_path).strip() != topic:
            parser.error("У этой задачи очереди другая сохранённая тема.")
        if not topic_path.exists():
            save(topic_path, topic + "\n")
    else:
        run = args.run.resolve()
        if run.parent != RUNS or not (run / "topic.txt").is_file():
            parser.error("Укажи существующую папку запуска внутри runs.")
    print(run, flush=True)
    try:
        if args.command == "note":
            log_event(run, "telegram", args.status, args.detail)
        elif args.command == "verify":
            verify_publication(run)
            log_event(run, "telegram", "verified", "SUMMARY.md")
        else:
            if args.command in ("start", "resume") and not (run / "article.txt").is_file():
                log_event(run, "article", "ready_for_session", "Подготовка в текущей сессии Codex.")
                print("Папка подготовлена. Продолжи этапы в текущей сессии Codex.")
                return 0
            _, _, count = ready(run)
            log_event(run, "article", "ready", f"{count} слов")
            print(f"Статья готова к публикации. {count} слов. Чат Telegram {TARGET}.")
    except (OSError, ValueError) as exc:
        stage = "telegram" if args.command == "verify" else "article"
        log_event(run, stage, "failed", str(exc))
        print(f"Сбой. {exc}", file=sys.stderr)
        return 1
    finally:
        refresh_report()
    return 0


if __name__ == "__main__":
    sys.exit(main())
