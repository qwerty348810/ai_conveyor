# Настройка QA-конвейера на subtask4llm

## 1. Выбрать скиллы

В `3 (3).zip` найдено 32 файла `SKILL.md`.

| Папка в архиве | Скиллы |
| --- | --- |
| `3/my_skills/` | `task-testing`, `task-test`, `browser-testing`, `qa-completion-gate`, `android-emulator-sms-push`, `physical-android-testing`, `physical-device-push`, `report-task`, `report-design`, `yt-comment`, `feature-assessment`, `incident-task`, `negative-reviews` |
| `3/my_skills/.system/` | `create-statusline`, `imagegen`, `openai-docs`, `review-agent`, `skill-creator`, `skill-installer` |
| `3/writing-skills/articles/` | `article-writing`, `pishi-normalno`, `redaktura`, `statya`, `storytelling`, `writing-shape` |
| `3/writing-skills/work/` | `human-writing`, `humanizer-ru`, `infostyle`, `internal-comms`, `issue-writing`, `technical-writing`, `write-spec` |

В `final.zip` файлов `SKILL.md` нет. Там CSV, JSON и Python-скрипты обработки данных.

Для первого браузерного прогона достаточно `task-testing`, `browser-testing` и `qa-completion-gate`. `task-test` понадобится, если нужно разворачивать ветку. Для QA-gate используй актуальный локальный `~/.codex-2/skills/qa-completion-gate/scripts/check.py`: у него есть `--freeze-scope` и сверка с `SCOPE.json`. Архивный `check.py` этих возможностей не имеет. Хуков `qa-session.py` и `qa-completion-stop.py` в архивах нет. [Как устроен stop](stop/README.md)

## 2. Задать входы и выходы этапов

Для каждого запуска выдели каталог с файлами одной задачи. В плане укажи ID, каталог и целевую среду.

| Этап | Скиллы | Результат |
| --- | --- | --- |
| `scope` | `task-testing`, `qa-completion-gate` | Читает задачу и согласованные комментарии YouTrack. Создаёт `CHECKLIST.json` и фиксирует обязательные ID через `check.py --freeze-scope CHECKLIST.json`. |
| `test` | `task-testing`, `browser-testing`, при необходимости `task-test` | Проверяет сценарии на указанном стенде, добавляет доказательства и обновляет чек-лист. |
| `review` | `qa-completion-gate` | В свежей сессии сверяет YouTrack, объём, стенд и доказательства. Записывает вердикт и конкретные пробелы в `VERIFICATION.md`. |

Промежуточный текст держи коротким. Требования, пути к материалам и результаты проверок храни в файлах. Runner передаёт всем шагам общую карту плана, а подробные итоги добавляет для шагов из `depends_on`.

## 3. Проверить формат плана

Сохрани пример как `qa-plan.json` в этой папке. Замени учебный номер и стенд перед рабочим запуском.

```json
{
  "version": 1,
  "goal": "Проверить QA-12345 и получить вердикт по обязательным сценариям",
  "context": "Учебный пример. Артефакты лежат в qa-run/. Публикация результатов в YouTrack в этот план не входит.",
  "steps": [
    {
      "id": "scope",
      "title": "Собрать обязательные сценарии",
      "task": "Сверить описание задачи и согласованные комментарии. Заполнить CHECKLIST.json и зафиксировать обязательные ID в SCOPE.json.",
      "acceptance": ["CHECKLIST.json заполнен", "Обязательные ID совпадают в обоих файлах"],
      "depends_on": []
    },
    {
      "id": "test",
      "title": "Проверить сценарии",
      "task": "Выполнить проверки на согласованном стенде, записать фактические статусы и пути к доказательствам.",
      "acceptance": ["У каждого проверенного сценария есть результат и доказательство", "У каждого блокера есть причина и следующий шаг"],
      "depends_on": ["scope"]
    },
    {
      "id": "review",
      "title": "Сверить результат с требованиями",
      "task": "Сопоставить требования YouTrack, SCOPE.json, CHECKLIST.json и доказательства. Записать вердикт и пробелы в VERIFICATION.md.",
      "acceptance": ["В VERIFICATION.md есть вердикт и привязка к ID сценариев"],
      "depends_on": ["scope", "test"]
    }
  ]
}
```

Из корня проекта запусти проверку плана без вызовов модели.

```bash
`python3 subtask4llm/skills/subtask4llm-codex/scripts/run_workflow.py` (исходник в локальной папке `exemples prodjects`, в репозиторий не входит) \
  qa-plan.json --workspace . --dry-run
```

## 4. Добавить выбор скиллов в рабочую копию runner

В текущем формате плана поля `skills` нет. Runner отключает у дочерних сессий свой собственный скилл через `skills.config`.

1. Добавь к шагу поле `skills` со списком имён. При чтении плана проверь, что каждому имени соответствует известный `SKILL.md`.
2. В `build_prompt` добавь только пути к скиллам текущего шага и указание прочитать их `SKILL.md`. Оставь ссылки на дополнительные материалы внутри скиллов.
3. В `build_command` сформируй `skills.config` для обнаруженных скиллов, исключённых из текущего шага. Сохрани отключение скилла самого оркестратора. Проверь в `--dry-run`, что правила различаются для `scope`, `test` и `review`.
4. Замени встроенный `--yolo` явным режимом песочницы. Для шагов, пишущих артефакты внутри рабочего каталога, используй `--sandbox workspace-write`. Включи это в вывод пробного запуска.

Runner-код: `exemples prodjects/subtask4llm/skills/subtask4llm-codex/scripts/run_workflow.py` · [Настройки Codex](https://developers.openai.com/codex/config-reference)

## 5. Подключить QA-gate и проверить первый запуск

1. После `scope` проверь наличие `SCOPE.json`. После `test` запускай `check.py CHECKLIST.json` из управляющего кода. Передавай дальше его код выхода и список незакрытых ID.
2. Если gate вернул `NOT READY`, сохрани причины и оставь задачу открытой. Код `0` допускает переход к независимому ревью. Итоговый `READY` требует положительного вердикта ревьюера.
3. На учебной задаче проверь два случая: обязательный сценарий с доказательством и обязательный сценарий без доказательства. Сверь журналы и `VERIFICATION.md`: в первом случае возможен `READY` после ревью, во втором должен остаться конкретный незакрытый ID.
4. После учебного прогона проверь чтение YouTrack и доступ к тестовому стенду из дочерних сессий. При необходимости подставь в план рабочую задачу и каталог её артефактов.

В этом варианте вызывает `check.py` сам конвейер. Хук `Stop` нужен, если ты хочешь аналогичную проверку и при ручной работе в обычном диалоге CLI-агента.
