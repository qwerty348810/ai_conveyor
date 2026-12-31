"""Проверки переходов и итоговый статус учебного конвейера."""


def index_rows(rows, expected_ids):
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("Ожидался список проверок с ID")
    ids = [row.get("id") for row in rows]
    if not all(isinstance(case_id, str) for case_id in ids):
        raise ValueError("ID проверки должен быть строкой")
    if len(ids) != len(expected_ids) or set(ids) != set(expected_ids):
        raise ValueError("Ожидался ровно один результат для каждого обязательного ID")
    return dict(zip(ids, rows))


def check_plan(plan, cases):
    rows = index_rows(plan.get("checks"), cases)
    for case_id, row in rows.items():
        criterion = row.get("criterion")
        if not isinstance(criterion, str) or not criterion.strip():
            raise ValueError(f"{case_id}: отсутствует критерий проверки")


def check_execution(result, cases):
    rows = index_rows(result.get("results"), cases)
    for case_id, row in rows.items():
        output = row.get("output")
        if not isinstance(output, list) or not all(isinstance(value, str) for value in output):
            raise ValueError(f"{case_id}: ожидался список строк")
    return rows


def check_review(review, pairs):
    rows = index_rows(review.get("checks"), [pair["id"] for pair in pairs])
    verified_ids = []
    for pair in pairs:
        case_id = pair["id"]
        matches = pair["expected"] == pair["actual"]
        if rows[case_id].get("passed") is not matches:
            raise ValueError(f"{case_id}: вердикт ревью расходится с фактическим сравнением")
        if matches:
            verified_ids.append(case_id)
    return verified_ids

