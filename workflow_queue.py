"""Возвращает очередную задачу и сохраняет итог для командного запуска из Codex."""

import argparse
from datetime import datetime, timezone
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt
import json
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parent
WORKFLOWS = ROOT / "workflows"
FINISHED = ("completed", "failed", "blocked")


def workflow_directory(selected):
    if selected:
        workflow = (WORKFLOWS / selected).resolve()
    else:
        try:
            parts = Path.cwd().resolve().relative_to(WORKFLOWS).parts
        except ValueError:
            parts = ()
        if not parts:
            raise ValueError("Открой папку конвейера или укажи --workflow <папка-конвейера>.")
        workflow = (WORKFLOWS / parts[0]).resolve()
    if workflow.parent != WORKFLOWS:
        raise ValueError("Укажи папку конвейера внутри проекта.")
    if not all((workflow / name).is_file() for name in ("README.md", "AGENTS.md", "QUEUE.json")):
        raise ValueError(f"В папке {workflow.name} нужны README.md, AGENTS.md и QUEUE.json.")
    return workflow


def read_queue(workflow):
    entries = json.loads((workflow / "QUEUE.json").read_text(encoding="utf-8"))
    if not isinstance(entries, list):
        raise ValueError("QUEUE.json должен содержать массив задач.")
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict) or any(
            not isinstance(entry.get(key), str) or not entry[key].strip()
            for key in ("id", "command")
        ):
            raise ValueError("У каждой задачи нужны строковые id и command.")
        task_id = entry["id"]
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", task_id) or task_id in seen:
            raise ValueError(f"Недопустимый или повторяющийся ID {task_id}.")
        if entry.get("workflow", workflow.name) != workflow.name:
            raise ValueError(f"Задача {task_id} относится к другой папке конвейера.")
        entry["workflow"] = workflow.name
        seen.add(task_id)
    return entries


def evidence_file(evidence, workflow):
    path = Path(evidence)
    for candidate in (Path.cwd() / path, ROOT / path):
        resolved = candidate.resolve()
        if resolved.is_relative_to(workflow) and resolved.is_file():
            return resolved.relative_to(ROOT).as_posix()
    raise ValueError("Файл результата должен существовать внутри папки конвейера.")


def add_event(stream, entry, status, detail="", evidence=""):
    event = {
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "id": entry["id"], "workflow": entry["workflow"], "command": entry["command"],
        "status": status, "detail": detail, "evidence": evidence,
    }
    stream.seek(0, 2)
    stream.write(json.dumps(event, ensure_ascii=False) + "\n")
    stream.flush()
    return event


def next_task(stream, entries, states):
    current = next((event for event in states.values() if event["status"] == "running"), None)
    if current:
        entry = next((entry for entry in entries if entry["id"] == current["id"]), None)
        if entry is None or any(current[key] != entry[key] for key in ("workflow", "command")):
            raise ValueError(f"Восстанови запись {current['id']} в QUEUE.json до завершения задачи.")
        return current

    for entry in entries:
        state = states.get(entry["id"], {})
        if state and any(state[key] != entry[key] for key in ("workflow", "command")):
            raise ValueError(f"Для изменённой задачи {entry['id']} задай новый ID.")
        if state.get("status") in FINISHED:
            continue
        return add_event(stream, entry, "running")
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workflow", help="Имя папки конвейера внутри workflows/.")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("next")
    commands.add_parser("status")
    finish = commands.add_parser("finish")
    finish.add_argument("id")
    finish.add_argument("status", choices=FINISHED)
    finish.add_argument("detail")
    finish.add_argument("--evidence", default="")
    retry = commands.add_parser("retry")
    retry.add_argument("id")
    args = parser.parse_args()
    try:
        workflow = workflow_directory(args.workflow)
        entries = read_queue(workflow)
        with (workflow / "queue-log.jsonl").open("a+", encoding="utf-8") as stream:
            if fcntl is not None:
                fcntl.flock(stream, fcntl.LOCK_EX)
            else:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise BlockingIOError(exc.errno, exc.strerror) from exc
            stream.seek(0)
            states = {}
            for line in stream:
                event = json.loads(line)
                states[event["id"]] = event
            if args.action == "next":
                result = next_task(stream, entries, states)
            elif args.action == "status":
                result = [
                    states.get(entry["id"], {**entry, "status": "pending"})
                    for entry in entries
                ]
            else:
                state = states.get(args.id)
                if state is None or state.get("workflow") != workflow.name:
                    raise ValueError(f"Задача {args.id} ещё не запускалась в этой очереди.")
                if args.action == "retry":
                    if state["status"] not in ("failed", "blocked"):
                        raise ValueError("Повтор доступен для задач со статусом failed или blocked.")
                    result = add_event(stream, state, "pending", "Назначен повтор", state["evidence"])
                else:
                    if state["status"] != "running":
                        raise ValueError(f"Задача {args.id} сейчас не выполняется.")
                    evidence = evidence_file(args.evidence, workflow) if args.evidence else ""
                    if args.status == "completed" and not evidence:
                        raise ValueError("Для завершённой задачи укажи файл с подтверждением результата.")
                    result = add_event(stream, state, args.status, args.detail, evidence)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.action != "status":
        report = ROOT / "workflow-reports" / "build.py"
        if report.is_file():
            try:
                subprocess.run([sys.executable, "-B", str(report), "--quiet"], check=True, timeout=10)
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"Журнал прогонов не обновлён. {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
