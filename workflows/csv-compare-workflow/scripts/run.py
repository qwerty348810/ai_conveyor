"""Полностью локальное сравнение двух таблиц по уникальному ключу."""

import argparse
import csv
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
import tempfile
from time import perf_counter


ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "runs"
STAGES = {"validate": "Подготовка CSV", "compare": "Сравнение строк", "verify": "Проверка результата"}
FILES = {"inputs.json": "Проверенные данные", "comparison.json": "Различия",
         "SUMMARY.md": "Текстовый итог", "events.jsonl": "Журнал этапов"}


def now():
    return datetime.now(timezone.utc).isoformat()


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def write(path, text):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def read_table(path, key):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        header = next(reader, [])
        if not header:
            raise ValueError(f"{path.name}: отсутствует заголовок.")
        if any(not name.strip() for name in header) or len(set(header)) != len(header):
            raise ValueError(f"{path.name}: пустые или повторяющиеся названия колонок.")
        if key not in header:
            raise ValueError(f"{path.name}: отсутствует колонка {key}.")
        rows = {}
        identifiers = {}
        for values in reader:
            if not values:
                continue
            line = reader.line_num
            if len(values) != len(header):
                raise ValueError(f"{path.name}: неверное число полей в строке {line}.")
            row = dict(zip(header, values))
            identifier = row[key]
            if not identifier.strip():
                raise ValueError(f"{path.name}: пустой {key} в строке {line}.")
            if identifier in rows:
                raise ValueError(
                    f"{path.name}: повтор ключа {key} {identifier!r} "
                    f"в строках {identifiers[identifier]} и {line}."
                )
            rows[identifier] = row
            identifiers[identifier] = line
        return header, rows


def validate(run, config):
    key = config["key"]
    before_path, after_path = map(Path, (config["before"], config["after"]))
    before_header, before = read_table(before_path, key)
    after_header, after = read_table(after_path, key)
    if set(before_header) != set(after_header):
        missing = ", ".join(sorted(set(before_header) - set(after_header))) or "нет"
        extra = ", ".join(sorted(set(after_header) - set(before_header))) or "нет"
        raise ValueError(f"Колонки различаются. Отсутствуют во втором файле: {missing}. Лишние: {extra}.")
    write_json(run / "inputs.json", {"key": key, "columns": before_header, "before": before, "after": after})


def compare(run, _config):
    snapshot = load(run / "inputs.json")
    before, after = snapshot["before"], snapshot["after"]
    added = {identifier: after[identifier] for identifier in after.keys() - before.keys()}
    removed = {identifier: before[identifier] for identifier in before.keys() - after.keys()}
    changed = {}
    unchanged = 0
    for identifier in before.keys() & after.keys():
        original, revised = before[identifier], after[identifier]
        if original == revised:
            unchanged += 1
            continue
        changed[identifier] = {
            column: {"before": original[column], "after": revised[column]}
            for column in snapshot["columns"] if original[column] != revised[column]
        }
    write_json(run / "comparison.json", {
        "key": snapshot["key"],
        "added": dict(sorted(added.items())),
        "removed": dict(sorted(removed.items())),
        "changed": dict(sorted(changed.items())),
        "unchanged": unchanged,
    })


def verify(run, _config):
    snapshot = load(run / "inputs.json")
    result = load(run / "comparison.json")
    before, after = snapshot["before"], snapshot["after"]
    added, removed, changed = (result[name] for name in ("added", "removed", "changed"))
    if any(not isinstance(group, dict) for group in (added, removed, changed)):
        raise ValueError("Различия должны содержать записи по ключу.")
    if result["key"] != snapshot["key"] or (
        added.keys() != after.keys() - before.keys() or removed.keys() != before.keys() - after.keys()
    ):
        raise ValueError("Ключ или состав добавленных и удалённых записей не совпадает с исходными данными.")
    common = before.keys() & after.keys()
    if not changed.keys() <= common or result["unchanged"] != len(common) - len(changed):
        raise ValueError("Состав изменённых записей или счётчик совпадений некорректен.")
    rebuilt = {identifier: row.copy() for identifier, row in before.items()}
    for identifier, row in removed.items():
        if rebuilt.pop(identifier) != row:
            raise ValueError(f"Удалённая строка {identifier!r} отличается от исходной.")
    for identifier, edits in changed.items():
        if not isinstance(edits, dict) or not edits or snapshot["key"] in edits:
            raise ValueError(f"Некорректный набор изменений для ключа {identifier!r}.")
        for column, difference in edits.items():
            value = rebuilt[identifier]
            if column not in value or value[column] != difference["before"] or difference["before"] == difference["after"]:
                raise ValueError(f"Некорректное изменение {column!r} для ключа {identifier!r}.")
            value[column] = difference["after"]
    rebuilt.update(added)
    if rebuilt != after:
        raise ValueError("Применённые различия не восстанавливают второй CSV.")
    return (
        f"Добавлено: {len(added)}\nУдалено: {len(removed)}\n"
        f"Изменено: {len(changed)}\nСовпадает: {result['unchanged']}\n"
    )


def refresh_reports():
    builder = ROOT.parents[1] / "workflow-reports" / "build.py"
    if builder.is_file():
        try:
            subprocess.run([sys.executable, "-B", str(builder), "--quiet"], check=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"Журнал прогонов не обновлён. {error}", file=sys.stderr)


def make_report(config):
    return {
        "title": f"{Path(config['before']).name} → {Path(config['after']).name}",
        "workflow_name": "Сравнение CSV", "kind": "Локальный прогон",
        "status": "pending", "started": now(), "finished": None, "issue": "",
        "config": config, "artifacts": FILES,
        "stages": [{"name": name, "status": "not_run", "attempts": 0} for name in STAGES.values()],
    }


def save_event(run, step, state, detail):
    with (run / "events.jsonl").open("a", encoding="utf-8") as file:
        file.write(json.dumps({"time": now(), "stage": step, "status": state, "detail": detail},
                              ensure_ascii=False) + "\n")


def run_stage(run, report, step):
    handlers = {"validate": validate, "compare": compare, "verify": verify}
    index = list(STAGES).index(step)
    previous = report["stages"][:index]
    entry = report["stages"][index]
    if entry["status"] == "completed":
        print(f"Этап «{STAGES[step]}» уже выполнен.")
        return
    if any(item["status"] != "completed" for item in previous):
        raise ValueError("Сначала выполни предыдущие этапы.")
    started = perf_counter()
    report.update(status="running", finished=None, issue="")
    entry.update(status="running", attempts=entry["attempts"] + 1)
    write_json(run / "run-report.json", report)
    save_event(run, step, "running", STAGES[step])
    try:
        summary = handlers[step](run, report["config"])
    except (OSError, ValueError, csv.Error, KeyError, TypeError, KeyboardInterrupt) as error:
        stopped = isinstance(error, KeyboardInterrupt)
        state = "interrupted" if stopped else "failed"
        reason = "Запуск прерван." if stopped else str(error)
        report.update(status=state, finished=now(), issue=reason)
        entry.update(status=state, seconds=round(perf_counter() - started, 3))
        write(run / "SUMMARY.md", f"# {report['title']}\n\nЭтап «{STAGES[step]}» остановлен.\n\n{reason}\n")
        write_json(run / "run-report.json", report)
        save_event(run, step, state, reason)
        raise ValueError(reason) from error
    entry.update(status="completed", seconds=round(perf_counter() - started, 3))
    if step == "verify":
        write(run / "SUMMARY.md", f"# {report['title']}\n\nРезультат проверен.\n\n{summary}")
        report.update(status="completed", finished=now())
        report.pop("resume", None)
        print(summary.rstrip())
    else:
        report.update(status="ready")
    write_json(run / "run-report.json", report)
    save_event(run, step, "completed", STAGES[step])
    print(f"Этап «{STAGES[step]}» выполнен.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("validate", "run"):
        command = sub.add_parser(action)
        command.add_argument("before", type=Path)
        command.add_argument("after", type=Path)
        command.add_argument("--key", default="id")
        command.add_argument("--run-id")
    for action in ("compare", "verify", "resume"):
        command = sub.add_parser(action)
        command.add_argument("run_id")
    args = parser.parse_args()
    if args.run_id is not None and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,69}", args.run_id):
        parser.error("ID запуска должен содержать только буквы, цифры, дефис и подчёркивание.")

    if RUNS.resolve().parent != ROOT:
        parser.error("Папка runs должна находиться внутри конвейера.")
    config = None
    if args.action in ("validate", "run"):
        config = {"before": str(args.before.resolve()), "after": str(args.after.resolve()), "key": args.key}
        RUNS.mkdir(exist_ok=True)
        run = RUNS / args.run_id if args.run_id else Path(tempfile.mkdtemp(prefix="run-", dir=RUNS))
        if run.is_symlink():
            parser.error("Папка запуска должна находиться внутри runs.")
        run.mkdir(exist_ok=True)
    else:
        run = RUNS / args.run_id
        if run.is_symlink() or not (run / "run-report.json").is_file():
            parser.error("Укажи ID существующего прогона.")
    print(f"Прогон: {run}", flush=True)

    try:
        with (run / ".lock").open("a", encoding="utf-8") as lock:
            flock(lock, LOCK_EX | LOCK_NB)
            report_file = run / "run-report.json"
            report = load(report_file) if report_file.is_file() else make_report(config)
            if config is not None and config != report["config"]:
                raise ValueError("Этот ID относится к другим входным файлам или ключу. Укажи новый ID.")
            if report["status"] != "completed":
                report["resume"] = f"python3 -B scripts/run.py resume {run.name}"
                write_json(report_file, report)
            for step in (STAGES if args.action in ("run", "resume") else (args.action,)):
                run_stage(run, report, step)
    except BlockingIOError:
        print("Этот прогон уже выполняется.", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"Сбой. {error}", file=sys.stderr)
        return 1
    finally:
        refresh_reports()
    return 0


if __name__ == "__main__":
    sys.exit(main())
