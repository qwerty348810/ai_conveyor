"""Готовит входы этапов и фиксирует проверку или возврат статьи на исправление."""

import argparse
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
import subprocess
import sys

from run import CONFIG, ROOT, RUNS, check_length, log_event, read, ready, refresh_report, save, sources


class Blocked(ValueError):
    """Проверке не хватает входа."""


def required(run, name):
    try:
        text = read(run / name).strip()
    except FileNotFoundError as error:
        raise Blocked(f"Подготовь {name}.") from error
    if not text:
        raise Blocked(f"Заполни {name}.")
    return text


def write_json(path, value):
    save(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def feedback_at(run):
    path = run / "feedback.json"
    return json.loads(read(path)) if path.is_file() else {}


def return_for_revision(run, candidate, stage, criterion, evidence, instruction):
    previous = feedback_at(run)
    finding = {
        "return_to": stage, "criterion": criterion, "evidence": evidence,
        "instruction": instruction, "rejected_candidate": candidate,
    }
    if all(previous.get(key) == value for key, value in finding.items()):
        print(previous["instruction"], file=sys.stderr)
        return 3 if previous["status"] == "revision_required" else 1

    number = previous.get("returns", 0) + 1
    limit = CONFIG["max_revision_returns"]
    can_retry = number <= limit
    detail = f"{criterion}. {evidence} {instruction}"
    write_json(run / "feedback.json", {
        **finding, "returns": min(number, limit),
        "status": "revision_required" if can_retry else "failed",
    })
    log_event(run, "review", "revision_required" if can_retry else "failed", detail)
    if not can_retry:
        save(run / "SUMMARY.md", f"Статья не прошла проверку после {limit} возвратов.\n\n{detail}\n")
    print(detail if can_retry else f"Лимит возвратов исчерпан. {detail}", file=sys.stderr)
    return 3 if can_retry else 1


def preflight(run, stage):
    topic = required(run, "topic.txt")
    feedback = feedback_at(run)
    if feedback.get("status") == "failed":
        raise ValueError("Лимит возвратов исчерпан. Причина в SUMMARY.md.")
    if stage == "research":
        data = {"topic": topic}
        if feedback.get("return_to") == "research":
            data.update(feedback=feedback["instruction"], evidence=feedback["evidence"])
        output = run / "research-input.json"
        write_json(output, data)
        log_event(run, "research", "started", f"Подготовлены входы: {output.name}.")
        print(output)
        return 0
    items = sources(required(run, "sources.json"))
    facts = [{key: item[key] for key in ("url", "title", "facts")} for item in items]
    data = {"topic": topic, "facts": facts}
    if stage == "edit":
        data["draft"] = feedback.get("rejected_candidate") or required(run, "draft.txt")
        if feedback:
            data["feedback"] = {key: feedback[key] for key in ("criterion", "evidence", "instruction")}
    if stage in ("review", "assess"):
        if (run / "article.txt").is_file() and not (run / "review-input.json").is_file():
            raise ValueError("Этот запуск уже утверждён по прежней схеме. Используй run.py check.")
        candidate = required(run, "candidate.txt")
        try:
            check_length(candidate)
        except ValueError as error:
            return return_for_revision(run, candidate, "edit", "Объём", str(error),
                                       "Скорректируй объём и сохрани новый candidate.txt.")
        data.update(candidate=candidate, attempt=feedback.get("returns", 0) + 1)
        if stage == "assess":
            prepared = json.loads(required(run, "review-input.json"))
            if prepared != data:
                raise Blocked("Входы ревью изменились. Подготовь их повторно и проведи ревью заново.")
            verdict = json.loads(required(run, "review.json"))
            if not isinstance(verdict, dict) or type(verdict.get("passed")) is not bool:
                raise ValueError("В review.json нужно булево поле passed.")
            if verdict.get("attempt") != data["attempt"]:
                raise Blocked("Обнови review.json для текущей попытки.")
            if verdict["passed"]:
                save(run / "article.txt", candidate + "\n")
                ready(run)
                log_event(run, "review", "completed", f"Попытка {data['attempt']}. {verdict.get('notes', '')}")
                print(f"Статья прошла ревью. Попытка {data['attempt']}.")
                return 0
            keys = ("evidence", "instruction")
            if verdict.get("return_to") not in ("research", "edit") or any(
                not isinstance(verdict.get(key), str) or not verdict[key].strip() for key in keys
            ):
                raise ValueError("Для возврата укажи return_to, evidence и instruction.")
            return return_for_revision(run, candidate, verdict["return_to"], "Редакционная проверка",
                                       verdict["evidence"], verdict["instruction"])

        output = run / "review-input.json"
        if output.is_file() and json.loads(read(output)) == data:
            print(output)
            return 0
        skill = (ROOT / CONFIG["edit_skill"]).resolve()
        audit = skill.parent / "scripts" / "audit_russian_text.py"
        result = subprocess.run(
            [sys.executable, "-B", str(audit), str(run / "candidate.txt"), "--genre", "social", "--strict"],
            capture_output=True, text=True, timeout=30,
        )
        save(run / "audit.log", result.stdout + result.stderr)
        if result.returncode not in (0, 1, 2):
            raise Blocked("Аудитор не смог проверить текст. Подробности в audit.log.")
        if result.returncode:
            if "Найдено:" not in result.stdout:
                raise Blocked("Аудитор не выдал вердикт. Подробности в audit.log.")
            return return_for_revision(run, candidate, "edit", "Языковой аудит",
                                       result.stdout.strip(), "Исправь ошибки из audit.log.")
        old_review = run / "review.json"
        if old_review.is_file() and not (run / "article.txt").is_file():
            old_review.unlink()
    output = run / f"{stage}-input.json"
    write_json(output, data)
    log_event(run, stage, "started", f"Подготовлены входы: {output.name}.")
    print(output)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("research", "draft", "edit", "review", "assess"))
    parser.add_argument("run", type=Path)
    args = parser.parse_args()
    run = args.run.resolve()
    if run.parent != RUNS or not (run / "topic.txt").is_file():
        parser.error("Укажи папку запуска в runs/.")
    stage = "review" if args.stage == "assess" else args.stage
    try:
        with (run / ".stages.lock").open("a") as lock:
            flock(lock, LOCK_EX | LOCK_NB)
            return preflight(run, args.stage)
    except (Blocked, FileNotFoundError, BlockingIOError, subprocess.TimeoutExpired) as error:
        log_event(run, stage, "blocked", str(error))
        print(str(error), file=sys.stderr)
        return 2
    except (OSError, ValueError) as error:
        log_event(run, stage, "failed", str(error))
        print(str(error), file=sys.stderr)
        return 1
    finally:
        refresh_report()


if __name__ == "__main__":
    sys.exit(main())
