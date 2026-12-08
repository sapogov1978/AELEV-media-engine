"""Учёт ИИ без блокировки по бюджету."""

import sqlalchemy as sa
from alembic import op

revision = "0058_ai_cost_reporting"
down_revision = "0057_installation_configuration"
branch_labels = None
depends_on = None

_OUTCOME = (
    "(status = 'reserved' AND settled_at IS NULL AND actual_microusd IS NULL "
    "AND input_tokens IS NULL AND output_tokens IS NULL) "
    "OR (status = 'settled' AND settled_at IS NOT NULL {cost} "
    "AND input_tokens IS NOT NULL AND input_tokens >= 0 "
    "AND output_tokens IS NOT NULL AND output_tokens >= 0) "
    "OR (status = 'cancelled' AND settled_at IS NOT NULL "
    "AND actual_microusd IS NOT NULL AND actual_microusd = 0 "
    "AND input_tokens IS NULL AND output_tokens IS NULL)"
)


def upgrade() -> None:
    op.alter_column("ai_usage", "maximum_microusd", existing_type=sa.BigInteger(), nullable=True)
    op.drop_constraint("ck_ai_usage_outcome", "ai_usage")
    op.create_check_constraint(
        "ck_ai_usage_outcome",
        "ai_usage",
        _OUTCOME.format(
            cost=(
                "AND ((maximum_microusd IS NULL AND actual_microusd IS NULL) "
                "OR (maximum_microusd IS NOT NULL AND actual_microusd IS NOT NULL "
                "AND actual_microusd >= 0))"
            )
        ),
    )
    # Прежний обработчик назначал повтор ровно на начало следующего месяца UTC.
    # Код ошибки был общим, поэтому проверяем также вид задачи и время попытки.
    op.execute("""
        UPDATE jobs AS job
        SET state = 'queued', available_at = least(job.available_at, clock_timestamp()),
            updated_at = clock_timestamp(),
            max_attempts = greatest(job.max_attempts, job.attempts + 1)
        FROM job_attempts AS attempt
        WHERE job.kind IN (
            'editorial.translate', 'editorial.fact_check', 'editorial.external_ranking',
            'editorial.development_news', 'editorial.selection', 'editorial.forward_preparation'
        )
          AND job.state IN ('queued', 'dead_letter')
          AND attempt.job_id = job.id AND attempt.number = job.attempts
          AND attempt.state IN ('retry', 'dead_letter') AND attempt.error_code = 'handler_error'
          AND job.available_at = (
            date_trunc('month', attempt.finished_at AT TIME ZONE 'UTC') + interval '1 month'
          ) AT TIME ZONE 'UTC'
    """)


def downgrade() -> None:
    op.drop_constraint("ck_ai_usage_outcome", "ai_usage")
    op.execute("""
        UPDATE ai_usage SET maximum_microusd = 1, actual_microusd = CASE
            WHEN status = 'settled' THEN 0 ELSE actual_microusd END
        WHERE maximum_microusd IS NULL
    """)
    op.alter_column("ai_usage", "maximum_microusd", existing_type=sa.BigInteger(), nullable=False)
    op.create_check_constraint(
        "ck_ai_usage_outcome",
        "ai_usage",
        _OUTCOME.format(cost="AND actual_microusd IS NOT NULL AND actual_microusd >= 0"),
    )
