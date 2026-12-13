"""Сохранить подтверждение неизменившихся языковых каналов."""

import sqlalchemy as sa
from alembic import op

revision = "0075_control_route_versions"
down_revision = "0074_development_editor"
branch_labels = None
depends_on = None

_TABLE = "publication_control_routes"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("proposed_platform_version", sa.Integer(), nullable=True))
    op.add_column(_TABLE, sa.Column("proposed_version", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_control_route_proposed_version",
        _TABLE,
        "(proposed_platform_version > 0 AND proposed_platform_version < platform_version)"
        " AND (proposed_version IS NULL OR (proposed_platform_version IS NOT NULL"
        " AND proposed_version > 0 AND proposed_version < version))",
    )
    # При добавлении языка и привязке по QR-коду прежний обработчик создавал пустые
    # маршруты. Вернуть подтверждённый маршрут можно только при непрерывной истории.
    op.execute("""
        WITH eligible AS (
            SELECT r.id, p.version AS platform_version, max(n.version) + 1 AS route_version
            FROM publication_control_routes r
            JOIN publication_destinations d ON d.id = r.destination_id
            JOIN publication_platforms p ON p.id = d.platform_id
            JOIN publication_account_bindings b ON b.destination_id = d.id
                AND b.credential_id::text = r.credential_ref
            JOIN credentials c ON c.id = b.credential_id
            JOIN publication_control_approvals a ON a.route_id = r.id
            JOIN publication_control_attempts t ON t.approval_id = a.id
            JOIN actors editor ON editor.id = a.actor_id
            JOIN publication_control_routes n ON n.destination_id = d.id AND n.version > r.version
            LEFT JOIN publication_control_approvals other ON other.route_id = n.id
            WHERE p.adapter_key = 'whatsapp' AND p.credential_mode = 'separate'
                AND p.enabled AND d.enabled AND p.version > r.platform_version
                AND EXISTS (
                    SELECT FROM publication_destinations added
                    JOIN publication_control_routes first ON first.destination_id = added.id
                    WHERE added.platform_id = p.id AND added.id <> d.id AND added.enabled
                        AND first.version = 1 AND first.platform_version = p.version
                        AND first.adapter_key = p.adapter_key AND first.destination_url = added.url
                )
                AND r.adapter_key = p.adapter_key AND r.language = d.language
                AND r.destination_url = d.url AND b.destination_url = d.url
                AND b.adapter_key = p.adapter_key
                AND b.credential_generation = p.credential_generation
                AND NOT EXISTS (
                    SELECT FROM publication_account_bindings newer
                    WHERE newer.destination_id = d.id AND newer.version > b.version
                )
                AND c.provider = p.adapter_key AND c.operation = 'publish' AND c.revoked_at IS NULL
                AND (c.expires_at IS NULL OR c.expires_at > now())
                AND a.revoked_at IS NULL AND t.state = 'published'
                AND t.observed_at = r.qualified_at
                AND editor.enabled AND EXISTS (
                    SELECT FROM actor_roles ar WHERE ar.actor_id = editor.id
                        AND ar.role IN ('editor', 'administrator')
                )
            GROUP BY r.id, p.version
            HAVING count(*) = p.version - r.platform_version
                AND max(n.version) - r.version = count(*)
                AND bool_and(
                    n.platform_version - r.platform_version = n.version - r.version
                    AND n.destination_url = r.destination_url AND n.language = r.language
                    AND n.adapter_key = r.adapter_key AND n.credential_ref = r.credential_ref
                    AND n.qualified_at IS NULL AND other.id IS NULL
                    AND n.proposed_at > r.qualified_at
                )
        )
        UPDATE publication_control_routes r
        SET proposed_version = r.version, proposed_platform_version = r.platform_version,
            version = e.route_version, platform_version = e.platform_version
        FROM eligible e WHERE e.id = r.id
    """)


def downgrade() -> None:
    op.execute(
        "UPDATE publication_control_routes SET platform_version = proposed_platform_version,"
        " version = coalesce(proposed_version, version), proposed_version = NULL,"
        " proposed_platform_version = NULL WHERE proposed_platform_version IS NOT NULL"
    )
    op.drop_constraint("ck_control_route_proposed_version", _TABLE, type_="check")
    op.drop_column(_TABLE, "proposed_version")
    op.drop_column(_TABLE, "proposed_platform_version")
