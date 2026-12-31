"""Запуск учебного QA-конвейера."""

import argparse
from datetime import datetime, timezone
import errno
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
from itertools import count
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack

from checks import check_execution, check_plan, check_review


ROOT = Path(__file__).resolve().parents[1]
STAGES = {"planning": "Планирование", "execution": "Выполнение", "review": "Проверка"}
EXIT_CODES = {"passed": 0, "failed": 1, "interrupted": 2}
NETWORK_ERROR = re.compile(
    r"connection (?:reset|refused|closed|timed out)|network is unreachable|"
    r"no route to host|dns error|failed to look up address|"
    r"temporary failure in name resolution|could not resolve host|"
    r"error sending request|stream disconnected|status(?: code)?[: ]+(?:429|50[0234])\b",
    re.IGNORECASE,
)
NETWORK_ERRNOS = {errno.ENETUNREACH, errno.ENETDOWN, errno.EHOSTUNREACH, errno.ECONNRESET,
                  errno.ECONNREFUSED, errno.ETIMEDOUT}


class TemporaryFailure(Exception):
    """Сбой, после которого можно повторить текущий этап."""


def save_text(path, text):
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)


def save_json(path, data):
    save_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def read_json(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name}: ожидался JSON-объект")
    return data


def read_checkpoint(path):
    checkpoint = read_json(path)
    if checkpoint.get("status") not in {"running", *EXIT_CODES}:
        raise ValueError("Неизвестный статус запуска.")
    for key in ("stages", "attempts", "required", "verified", "interruptions",
                "scenario", "cli", "issue"):
        if key not in checkpoint:
            raise ValueError(f"В контрольной точке отсутствует поле {key}.")
    if not isinstance(checkpoint["stages"], dict) or set(checkpoint["stages"]) != set(STAGES):
        raise ValueError("Некорректный список этапов.")
    if not isinstance(checkpoint["attempts"], dict) or set(checkpoint["attempts"]) != set(STAGES):
        raise ValueError("Некорректный список попыток.")
    return checkpoint


DEFAULT_CLI = [
    "codex", "exec", "--ephemeral", "--ignore-user-config", "--sandbox", "read-only",
    "--skip-git-repo-check", "--output-last-message", "{output}", "-",
]


def call_agent(stage, attempt, prompt, run_dir, cli):
    output = run_dir / f"{stage}-{attempt}.response"
    log = run_dir / f"{stage}-{attempt}.log"
    command = [part.replace("{output}", str(output)) for part in cli]
    capture = "{output}" not in cli
    agent = command[0]
    try:
        with log.open("w", encoding="utf-8") as log_file, \
                ExitStack() as stack:
            response = stack.enter_context(output.open("w", encoding="utf-8")) if capture else log_file
            result = subprocess.run(
                command, input=prompt, text=True, cwd=run_dir,
                stdout=response, stderr=log_file, timeout=120,
            )
    except subprocess.TimeoutExpired as exc:
        raise TemporaryFailure(f"{agent} не ответил за {exc.timeout} с. Журнал: {log.name}.") from exc
    if result.returncode:
        match = NETWORK_ERROR.search(log.read_text(encoding="utf-8", errors="replace"))
        if match:
            raise TemporaryFailure(f"Сбой связи или сервиса: {match.group(0)}. Журнал: {log.name}.")
        raise ValueError(f"{agent} вернул код {result.returncode}. Журнал: {log.name}.")
    return read_json(output)


def run_stage(stage, attempt, payload, fallback, run_dir, cli):
    skill = (ROOT / "skills" / stage / "SKILL.md").read_text(encoding="utf-8")
    inputs = json.dumps(payload, ensure_ascii=False, indent=2)
    prompt = f"{skill}\n\nВходные данные:\n{inputs}\n\nВерни только JSON без Markdown.\n"
    save_text(run_dir / f"{stage}.prompt.md", prompt)
    result = call_agent(stage, attempt, prompt, run_dir, cli) if cli else fallback(payload)
    save_json(run_dir / f"{stage}.json", result)
    return result


def demo_plan(payload):
    criteria = {
        "spaces": "Удалить внешние пробелы и пропустить пустую строку.",
        "duplicates": "Убрать дубликаты, сохранив порядок и регистр.",
        "empty": "Вернуть пустой список для пустых и пробельных строк.",
    }
    return {"checks": [
        {"id": case["id"], "criterion": criteria[case["id"]]} for case in payload["cases"]
    ]}


def demo_execution(payload):
    return {"results": [
        {"id": case["id"], "output": list(dict.fromkeys(
            value.strip() for value in case["input"] if value.strip()
        ))}
        for case in payload["cases"]
    ]}


def demo_review(payload):
    return {"checks": [
        {"id": pair["id"], "passed": pair["expected"] == pair["actual"]}
        for pair in payload["pairs"]
    ]}


def stage_input(stage, task, artifacts, scenario):
    if stage == "review":
        pairs = [
            {"id": case["id"], "expected": case["expected"],
             "actual": artifacts["execution"][case["id"]]["output"]}
            for case in task["cases"]
        ]
        if scenario == "mismatch":
            pairs[0]["expected"] = ["Учебное расхождение"]
        return {"pairs": pairs}
    inputs = [{"id": case["id"], "input": case["input"]} for case in task["cases"]]
    payload = {"requirement": task["requirement"], "cases": inputs}
    if stage == "execution":
        payload["plan"] = artifacts["planning"]
    return payload


def validate_result(stage, result, payload, checkpoint):
    if stage == "planning":
        check_plan(result, checkpoint["required"])
        return result
    if stage == "execution":
        return check_execution(result, checkpoint["required"])
    verified = check_review(result, payload["pairs"])
    checkpoint["verified"] = verified
    failed_ids = [case_id for case_id in checkpoint["required"] if case_id not in verified]
    if failed_ids:
        raise ValueError("Не пройдены сценарии: " + ", ".join(failed_ids))
    return result


def publish(run_dir, checkpoint, status, issue=None):
    if checkpoint.get("status") != status or not checkpoint.get("finished"):
        checkpoint["finished"] = datetime.now(timezone.utc).isoformat()
    checkpoint["status"] = status
    checkpoint["issue"] = issue
    save_json(run_dir / "checkpoint.json", checkpoint)
    save_json(run_dir / "summary.json", {
        key: checkpoint[key] for key in ("status", "stages", "required", "verified", "issue")
    })
    labels = {"passed": "выполнена", "interrupted": "приостановлена", "failed": "завершилась с ошибкой"}
    completed = ", ".join(
        STAGES[stage] for stage, value in checkpoint["stages"].items() if value == "passed"
    )
    summary = (
        f"Задача {labels[status]}.\n"
        f"Пройденные этапы: {completed or 'нет'}.\n"
        f"Подтверждено сценариев: {len(checkpoint['verified'])} из {len(checkpoint['required'])}.\n"
    )
    if issue:
        summary += f"Что помешало: {issue}\n"
    if status == "passed" and checkpoint["interruptions"]:
        summary += f"Выполнение восстановлено после сбоев: {len(checkpoint['interruptions'])}.\n"
    if status == "interrupted":
        runner = shlex.quote(str(Path(__file__).resolve()))
        summary += f"Продолжить: python3 -B {runner} --resume {shlex.quote(str(run_dir))}\n"
    save_text(run_dir / "SUMMARY.md", summary)
    print(summary, end="", flush=True)
    return EXIT_CODES[status]


def run_attempts(stage, payload, run_dir, checkpoint, retries):
    handlers = {"planning": demo_plan, "execution": demo_execution, "review": demo_review}
    for retry in count():
        checkpoint["attempts"][stage] += 1
        attempt = checkpoint["attempts"][stage]
        save_json(run_dir / "checkpoint.json", checkpoint)
        try:
            if stage == "review" and checkpoint["scenario"] == "blocked" and attempt == 1:
                raise TemporaryFailure("Учебный обрыв связи с сервисом эталонных данных.")
            return run_stage(stage, attempt, payload, handlers[stage], run_dir, checkpoint["cli"])
        except (TemporaryFailure, OSError) as exc:
            if isinstance(exc, OSError) and exc.errno not in NETWORK_ERRNOS:
                raise
            checkpoint["interruptions"].append({"stage": stage, "attempt": attempt, "reason": str(exc)})
            save_json(run_dir / "checkpoint.json", checkpoint)
            if retry == retries:
                raise TemporaryFailure(str(exc)) from exc
            print(f"{STAGES[stage]}: {exc} Повтор этапа.\n", flush=True, end="")
            time.sleep(min(2 ** min(retry + 1, 5), 30))


def run_workflow(run_dir, checkpoint, retries):
    if checkpoint["status"] in {"passed", "failed"}:
        return publish(run_dir, checkpoint, checkpoint["status"], checkpoint["issue"])

    artifacts = {}
    stage = "planning"
    try:
        task = read_json(run_dir / "task.json")
        for stage in STAGES:
            payload = stage_input(stage, task, artifacts, checkpoint["scenario"])
            previous = checkpoint["stages"][stage]
            if previous == "passed":
                result = read_json(run_dir / f"{stage}.json")
            else:
                if previous == "running":
                    checkpoint["interruptions"].append({
                        "stage": stage, "attempt": checkpoint["attempts"][stage],
                        "reason": "Процесс оборвался до сохранения результата этапа.",
                    })
                checkpoint["stages"][stage] = "running"
                checkpoint["status"] = "running"
                checkpoint["issue"] = None
                result = run_attempts(stage, payload, run_dir, checkpoint, retries)
            artifacts[stage] = validate_result(stage, result, payload, checkpoint)
            checkpoint["stages"][stage] = "passed"
            save_json(run_dir / "checkpoint.json", checkpoint)
    except (TemporaryFailure, KeyboardInterrupt) as exc:
        reason = str(exc) or "Выполнение прервано."
        if isinstance(exc, KeyboardInterrupt):
            checkpoint["interruptions"].append({
                "stage": stage, "attempt": checkpoint["attempts"][stage], "reason": reason
            })
        checkpoint["stages"][stage] = "interrupted"
        return publish(run_dir, checkpoint, "interrupted", f"{STAGES[stage]}: {reason}")
    except Exception as exc:
        checkpoint["stages"][stage] = "failed"
        if stage != "review":
            checkpoint["verified"] = []
        return publish(run_dir, checkpoint, "failed", f"{STAGES[stage]}: {exc}")

    if (any(status != "passed" for status in checkpoint["stages"].values())
            or set(checkpoint["verified"]) != set(checkpoint["required"])):
        return publish(run_dir, checkpoint, "failed", "Не подтверждены все обязательные этапы и сценарии.")
    return publish(run_dir, checkpoint, "passed")


def create_run(runs, args):
    task = read_json(ROOT / "task.json")
    run_dir = Path(tempfile.mkdtemp(dir=runs, prefix="run-"))
    checkpoint = {
        "status": "running", "issue": None, "scenario": args.scenario or "success",
        "started": datetime.now(timezone.utc).isoformat(),
        "cli": args.cli, "stages": dict.fromkeys(STAGES, "not_run"),
        "attempts": dict.fromkeys(STAGES, 0), "required": [case["id"] for case in task["cases"]],
        "verified": [], "interruptions": [],
    }
    save_json(run_dir / "task.json", task)
    save_json(run_dir / "checkpoint.json", checkpoint)
    return run_dir


def interrupt(signum, _frame):
    raise KeyboardInterrupt(f"Процесс получил {signal.Signals(signum).name}.")


def refresh_report():
    report = ROOT.parents[1] / "workflow-reports" / "build.py"
    if report.is_file():
        try:
            subprocess.run([sys.executable, "-B", str(report), "--quiet"], check=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Журнал прогонов не обновлён. {exc}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", action="store_true", help="этапы через Codex CLI (то же, что --cli по умолчанию)")
    parser.add_argument("--cli", type=lambda v: shlex.split(v), metavar="COMMAND",
                        help="команда CLI-агента (Codex, Claude Code, GLM и другие), например: "
                             "--cli \"codex exec --ephemeral --ignore-user-config --sandbox read-only --skip-git-repo-check -\" "
                             "или --cli \"claude -p\". Промпт уходит в stdin; плейсхолдер {output} подставляет путь файла ответа")
    parser.add_argument("--scenario", choices=("success", "blocked", "mismatch"))
    retry_options = parser.add_mutually_exclusive_group()
    retry_options.add_argument("--retries", type=int, default=2, help="повторы после временного сбоя")
    retry_options.add_argument("--wait-for-recovery", action="store_true",
                               help="продолжать повторы временных сбоев, пока процесс запущен")
    parser.add_argument("--resume", type=Path, help="путь к каталогу ранее начатого запуска")
    args = parser.parse_args()
    if args.retries < 0:
        parser.error("--retries должен быть неотрицательным")
    if args.codex and args.cli:
        parser.error("Укажите либо --codex, либо --cli")
    if args.codex:
        args.cli = list(DEFAULT_CLI)
    if args.resume and (args.cli or args.scenario):
        parser.error("Режим и сценарий берутся из контрольной точки при --resume")

    runs = ROOT / "runs"
    runs.mkdir(exist_ok=True)
    run_dir = args.resume.resolve() if args.resume else create_run(runs, args)
    if run_dir.parent != runs or not run_dir.is_dir():
        parser.error("Нужен каталог запуска из runs/")

    print(f"Артефакты: {run_dir}", flush=True)
    with (run_dir / ".lock").open("a", encoding="utf-8") as lock:
        try:
            flock(lock, LOCK_EX | LOCK_NB)
        except BlockingIOError:
            parser.error("Этот запуск уже выполняется")
        try:
            checkpoint = read_checkpoint(run_dir / "checkpoint.json")
        except (OSError, ValueError) as exc:
            message = f"Продолжение невозможно: контрольная точка недоступна или повреждена. {exc}"
            save_text(run_dir / "SUMMARY.md", message + "\n")
            print(message)
            refresh_report()
            return EXIT_CODES["failed"]
        signal.signal(signal.SIGTERM, interrupt)
        retries = None if args.wait_for_recovery else args.retries
        try:
            return run_workflow(run_dir, checkpoint, retries)
        finally:
            refresh_report()


if __name__ == "__main__":
    raise SystemExit(main())
