"""Собирает общую страницу из сохранённых запусков проекта."""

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
import shlex
import subprocess
import tempfile
from urllib.parse import quote


HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
WORKFLOWS = PROJECT / "workflows"
STATUSES = {
    "completed", "failed", "blocked", "interrupted", "partial",
    "running", "pending", "ready", "unknown", "not_run",
}
STATUS_ALIASES = {
    "passed": "completed", "verified": "completed", "reused": "completed",
    "fallback_completed": "completed", "started": "running", "ready_for_session": "running",
    "revision_required": "running",
}
ATTENTION = {"failed", "blocked", "interrupted", "partial"}
ARTICLE_STAGES = {
    "research": "Источники", "draft": "Черновик", "edit": "Вычитка",
    "review": "Редакционная проверка", "article": "Готовность статьи",
}
DEMO_STAGES = {"planning": "Планирование", "execution": "Выполнение", "review": "Проверка"}
EVENT_LABELS = {"diagnostics_recorded": "Диагностика", "ready_for_session": "Открыт для продолжения",
                "revision_required": "Возврат на исправление"}
WORKFLOW_NAMES = {
    "article-workflow": "Статьи для Telegram", "test-workflow": "Учебный QA",
    "csv-compare-workflow": "Сравнение CSV",
}



def read(path):
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""


def object_at(path):
    try:
        value = json.loads(read(path))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def events_at(path):
    for line in read(path).splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc).isoformat() if parsed.tzinfo else None


def file_time(path, created=False):
    stat = path.stat()
    seconds = getattr(stat, "st_birthtime", stat.st_mtime) if created else stat.st_mtime
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def status(value):
    if not isinstance(value, str):
        return "unknown"
    value = STATUS_ALIASES.get(value, value)
    return value if value in STATUSES else "unknown"


def link(path, label):
    path = path.resolve()
    if path.is_file() and path.is_relative_to(PROJECT):
        return {"label": label, "href": "../" + quote(path.relative_to(PROJECT).as_posix())}
    return None


def artifacts(run, names):
    return [result for name, label in names.items() if (result := link(run / name, label))]


def stage(name, state="not_run", **info):
    return {"name": name, "status": state, **info}


def article_run(run):
    records = list(events_at(run / "events.jsonl"))
    pilot = (run / "publication-check.json").is_file() or run.name.startswith("queue-pilot-")
    names = {
        **ARTICLE_STAGES,
        ("telegram_history" if pilot else "telegram"): "Сверка сообщения" if pilot else "Публикация",
    }
    names.update({key: value for key, value in {
        "telegram": "Публикация", "telegram_history": "Сверка сообщения",
    }.items() if any(event.get("stage") == key for event in records)})
    stages = {key: stage(name) for key, name in names.items()}
    active = None
    issue = ""
    outcome = "unknown"
    finished = None
    timeline = []
    first = next((value for event in records if (value := timestamp(event.get("time")))), None)
    for event in records:
        key = event.get("stage")
        state = status(event.get("status"))
        time = timestamp(event.get("time"))
        detail = event.get("detail", "")
        timeline.append({
            "name": names.get(key, "Прогон" if key == "run" else str(key or "Этап")),
            "status": state, "time": time, "detail": detail,
            "label": EVENT_LABELS.get(event.get("status")),
        })
        if state == "unknown":
            continue
        if key == "article" and state == "failed" and active in ARTICLE_STAGES and active != "article":
            key = active
        if key in stages:
            entry = stages[key]
            if event.get("status") == "started":
                entry["attempts"] = entry.get("attempts", 0) + 1
            entry.update(status=state, detail=detail)
        if key == "article" and state == "ready":
            stages[key]["status"] = "completed"
            if outcome not in {"completed", "partial", "blocked"}:
                outcome = "ready"
        elif key in ("telegram", "telegram_history", "run") and state == "completed":
            outcome, finished, issue = "completed", time, ""
        elif state in ATTENTION:
            outcome, finished, issue = state, time, detail
        elif state == "running":
            outcome, finished, issue = "running", None, ""
        elif state == "completed" and outcome in {"failed", "unknown"}:
            outcome, finished, issue = "running", None, ""
        if state == "running" and key in stages:
            active = key
    for metrics in events_at(run / "current-session-metrics.jsonl"):
        key = metrics.get("stage")
        duration = metrics.get("duration_seconds")
        if key in stages and type(duration) in (float, int) and duration >= 0:
            stages[key]["seconds"] = duration

    summary = read(run / "SUMMARY.md")
    if summary.startswith("Опубликовано.") and object_at(run / "publication.json").get("observed_text"):
        outcome, issue = "completed", ""
        finished = finished or timestamp(object_at(run / "publication.json").get("observed_at"))
        steps = stages.setdefault("telegram", stage("Публикация"))
        steps["status"] = "completed"
    if outcome == "unknown" and (run / "topic.txt").is_file():
        outcome = "pending"
    if pilot and "telegram_history" in stages and stages["telegram_history"]["status"] == "not_run" and outcome == "completed":
        stages.pop("telegram_history")
    links = artifacts(run, {
        "SUMMARY.md": "Итог", "events.jsonl": "Журнал этапов", "article.txt": "Статья",
        "feedback.json": "Замечание ревью",
        "sources.json": "Источники", "publication.json": "Подтверждение",
        "publication-check.json": "Сверка сообщения", "queue-check.json": "Проверка очереди",
    })
    return {
        "title": read(run / "topic.txt").strip() or run.name, "status": outcome,
        "started": first or file_time(run, created=True), "finished": finished,
        "stages": list(stages.values()), "timeline": timeline, "issue": issue,
        "kind": "Пилот" if pilot else None, "links": links,
        "resume": f"Продолжи конвейер статьи из папки runs/{run.name}" if outcome in ATTENTION | {"ready"} else None,
    }


def demo_run(run):
    checkpoint = object_at(run / "checkpoint.json")
    summary = object_at(run / "summary.json")
    saved = checkpoint or summary
    state = status(saved.get("status"))
    scenario = checkpoint.get("scenario")
    if not scenario:
        scenario = {"interrupted": "blocked", "blocked": "blocked", "failed": "mismatch"}.get(state, "success")
    modes = {"success": "Обычный прогон", "mismatch": "Расхождение", "blocked": "Обрыв связи"}
    stages = [
        stage(label, status(saved.get("stages", {}).get(key, "not_run")),
              attempts=checkpoint.get("attempts", {}).get(key))
        for key, label in DEMO_STAGES.items()
    ]
    title = object_at(run / "task.json").get("title") or object_at(run.parent.parent / "task.json").get("title")
    summary_path = run / "summary.json"
    started = timestamp(checkpoint.get("started"))
    finished = timestamp(checkpoint.get("finished")) if state not in {"running", "unknown"} else None
    return {
        "title": f"{title or run.name} · {modes.get(scenario, scenario)}", "status": state,
        "started": started or file_time(run, created=True),
        "finished": finished or (file_time(summary_path) if summary_path.is_file() and state not in {"running", "unknown"} else None),
        "elapsed_known": bool(started and finished),
        "stages": stages, "issue": saved.get("issue") or "",
        "timeline": [
            {"name": DEMO_STAGES.get(event.get("stage"), "Этап"), "status": "interrupted",
             "detail": event.get("reason", ""), "time": None}
            for event in checkpoint.get("interruptions", []) if isinstance(event, dict)
        ],
        "kind": "Учебный пример",
        "links": artifacts(run, {"SUMMARY.md": "Итог", "summary.json": "Статусы",
                                 "checkpoint.json": "Контрольная точка"}),
        "resume": (
            "python3 -B workflows/test-workflow/scripts/run.py --resume " + shlex.quote(f"workflows/test-workflow/runs/{run.name}")
            if state == "interrupted" and checkpoint else None
        ),
    }


def standard_run(run):
    data = object_at(run / "run-report.json")
    if not data:
        return None
    supplied_stages = data.get("stages")
    stages = []
    for entry in supplied_stages if isinstance(supplied_stages, list) else ():
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            stages.append({**entry, "status": status(entry.get("status"))})
    names = {"run-report.json": "Запись прогона"}
    if isinstance(data.get("artifacts"), dict):
        names.update({file: label for file, label in data["artifacts"].items()
                      if isinstance(label, str) and (run / file).resolve().is_relative_to(run)})
    return {
        "title": data.get("title") or run.name, "status": status(data.get("status")),
        "started": timestamp(data.get("started")) or file_time(run, created=True),
        "finished": timestamp(data.get("finished")), "stages": stages,
        "timeline": [
            {"name": event.get("stage") or "Этап", "status": status(event.get("status")),
             "time": timestamp(event.get("time")), "detail": event.get("detail", "")}
            for event in events_at(run / "events.jsonl")
        ],
        "issue": data.get("issue") or "", "resume": data.get("resume"),
        "kind": data.get("kind"), "links": artifacts(run, names),
        "seconds": data.get("seconds"), "workflow_name": data.get("workflow_name"),
    }


def queue_records():
    groups = {}
    for journal in sorted(WORKFLOWS.glob("*/queue-log.jsonl")):
        workflow = journal.parent.name
        for entry in events_at(journal):
            task = entry.get("id")
            if isinstance(task, str) and task and entry.get("workflow") == workflow:
                groups.setdefault((workflow, task), []).append(entry)
    return groups


def queue_label(record, fallback):
    return re.sub(r"^Опубликуй статью на тему\s+", "", record.get("command", "")).strip() or fallback


def collect():
    adapters = {"article-workflow": article_run, "test-workflow": demo_run}
    queue = queue_records()
    by_artifact = {
        (flow, (PROJECT / evidence).resolve().parent): (flow, task)
        for (flow, task), history in queue.items()
        if (evidence := history[-1].get("evidence"))
    }
    runs = []
    for run in sorted(WORKFLOWS.glob("*/runs/*")):
        if not run.is_dir() or not run.resolve().is_relative_to(WORKFLOWS):
            continue
        flow = run.parent.parent.name
        adapter = adapters.get(flow)
        folder = standard_run(run)
        if folder is None and adapter and (
            (run / "topic.txt").is_file() if flow == "article-workflow"
            else any((run / file).is_file() for file in ("checkpoint.json", "summary.json"))
        ):
            folder = adapter(run)
        if folder is None:
            continue
        key = (flow, run.name.removeprefix("queue-")) if run.name.startswith("queue-") else None
        if key not in queue:
            key = by_artifact.get((flow, run.resolve()))
        history = queue.pop(key, [])
        if history:
            last = history[-1]
            queue_state = status(last.get("status"))
            if folder["status"] != "completed" and queue_state in ATTENTION:
                folder.update(status=queue_state, finished=timestamp(last.get("time")), issue=last.get("detail") or "")
            folder["batch"] = last["id"]
        label = folder.pop("workflow_name", None) or WORKFLOW_NAMES.get(flow, flow)
        runs.append({**folder, "id": run.name, "workflow": flow, "workflowName": label})
    for (flow, task), history in queue.items():
        first, last = history[0], history[-1]
        state = status(last.get("status"))
        evidence = link(PROJECT / last["evidence"], "Итог очереди") if last.get("evidence") else None
        runs.append({
            "id": task, "workflow": flow, "workflowName": WORKFLOW_NAMES.get(flow, flow), "batch": task,
            "title": queue_label(last, task), "status": state, "started": timestamp(first.get("time")),
            "finished": timestamp(last.get("time")) if state in ATTENTION | {"completed"} else None,
            "issue": last.get("detail") if state in ATTENTION else "", "stages": [], "timeline": [],
            "links": [evidence] if evidence else [], "kind": "Очередь",
        })
    for run in runs:
        known_elapsed = run.pop("elapsed_known", True)
        if known_elapsed and run.get("seconds") is None and run.get("started") and run.get("finished"):
            elapsed = datetime.fromisoformat(run["finished"]) - datetime.fromisoformat(run["started"])
            if elapsed.total_seconds() >= 0:
                run["seconds"] = round(elapsed.total_seconds())
    return {
        "generated": datetime.now(timezone.utc).isoformat(), "schema": 1,
        "runs": sorted(runs, key=lambda run: run.get("started") or "", reverse=True),
    }


def save(path, text):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as file:
        temporary = Path(file.name)
        file.write(text)
    temporary.chmod(0o644)
    temporary.replace(path)


def build_pages():
    data = collect()
    template = read(HERE / "template.html")
    if template.count("__REPORT_DATA__") != 1:
        raise ValueError("Шаблон должен содержать один блок данных.")
    save(HERE / "runs.json", json.dumps(data, ensure_ascii=False, indent=2) + "\n")

    workflows = {
        file.parent.name: WORKFLOW_NAMES.get(file.parent.name, file.parent.name)
        for file in WORKFLOWS.glob("*/QUEUE.json")
    }
    by_workflow = {}
    for run in data["runs"]:
        flow = run["workflow"]
        workflows[flow] = run["workflowName"]
        by_workflow.setdefault(flow, []).append(run)

    def write_page(filename, page):
        payload = json.dumps(page, ensure_ascii=False, indent=2)
        save(HERE / filename, template.replace("__REPORT_DATA__", payload.replace("<", "\\u003c")))

    write_page("index.html", data)
    for flow, label in workflows.items():
        write_page(f"workflow-{flow}.html", {
            **data, "workflowName": label, "runs": by_workflow.get(flow, []),
        })
    return data, workflows, by_workflow


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quiet", action="store_true", help="Не выводить путь к обновлённому отчёту.")
    parser.add_argument("--open", action="store_true", help="Открыть отчёт текущего конвейера или общую страницу из корня проекта.")
    parser.add_argument("--workflow", help="Папка конвейера, отчёт которого нужно открыть или показать в выводе.")
    args = parser.parse_args()
    with (HERE / ".build.lock").open("a") as lock:
        flock(lock, LOCK_EX)
        data, workflows, by_workflow = build_pages()

    scope = args.workflow
    if args.open and scope is None:
        try:
            parts = Path.cwd().resolve().relative_to(PROJECT).parts
        except ValueError:
            parser.error("Открой папку проекта или укажи --workflow.")
        if parts:
            if len(parts) < 2 or parts[0] != "workflows":
                parser.error("Открой папку конвейера внутри workflows/ или укажи --workflow.")
            scope = parts[1]
    if scope is not None and scope not in workflows:
        parser.error(f"У конвейера {scope!r} нет отчёта. Нужен QUEUE.json или сохранённый прогон.")
    page = HERE / (f"workflow-{scope}.html" if scope else "index.html")
    if args.open:
        subprocess.run(["open", str(page)], check=True)
    if not args.quiet:
        runs = by_workflow.get(scope, []) if scope else data["runs"]
        print(f"{page} · {len(runs)} прогонов")


if __name__ == "__main__":
    main()
