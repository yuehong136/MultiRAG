"""Historical run summaries and token counts survive retirement of the evaluator."""

from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import EvaluationResult, EvaluationRun


def test_historical_evaluation_results_remain_readable(bootstrapped_engine: sa.Engine) -> None:
    run_id, result_id = uuid4().hex, uuid4().hex
    summary = {"total_cases": 1, "avg_precision": 1.0}
    usage = {"prompt_tokens": 2, "completion_tokens": 0, "total_tokens": 2, "estimated": True, "tokenizer": "cl100k_base", "prompt_source": "question_only"}
    with Session(bootstrapped_engine) as writer, writer.begin():
        writer.add(EvaluationRun(id=run_id, dataset_id=uuid4().hex, dialog_id=uuid4().hex, name="history", config_snapshot={}, created_by="tester", run_status="COMPLETED", metrics_summary=summary))
        writer.add(EvaluationResult(id=result_id, run_id=run_id, case_id=uuid4().hex, generated_answer="", retrieved_chunks=[], metrics={}, execution_time=0.0, token_usage=usage))
    try:
        with Session(bootstrapped_engine) as reader:
            run = reader.get(EvaluationRun, run_id)
            row = reader.get(EvaluationResult, result_id)
            assert run and run.to_dict()["metrics_summary"] == summary
            assert row and row.run_id == run_id and row.to_dict()["token_usage"] == usage
    finally:
        with Session(bootstrapped_engine) as cleaner, cleaner.begin():
            cleaner.execute(sa.delete(EvaluationResult).where(EvaluationResult.id == result_id))
            cleaner.execute(sa.delete(EvaluationRun).where(EvaluationRun.id == run_id))
