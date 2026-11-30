"""Create initial CRM schema

Revision ID: 0001
Revises:
Create Date: 2026-11-24 10:44:34.523615

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('users',
        sa.Column('id', sa.BigInteger(), nullable=False),
        sa.Column('name', sa.String(length=150), nullable=False),
        sa.Column('email', sa.String(length=255), nullable=False),
        sa.Column('password_hash', sa.String(length=255), nullable=False),
        sa.Column('role', sa.Enum('admin', 'manager', 'salesperson'), nullable=False),
        sa.Column('team_id', sa.BigInteger(), nullable=True),
        sa.Column('is_active', sa.Boolean(), nullable=False),
        sa.Column('theme', sa.Enum('light', 'dark', 'system'), nullable=False),
        sa.Column('created_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.Column('updated_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('email'),
        mysql_charset='utf8mb4',
        mysql_engine='InnoDB'
    )
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_users_team_id'), ['team_id'], unique=False)

    op.create_table('teams',
        sa.Column('id', sa.BigInteger(), nullable=False),
        sa.Column('name', sa.String(length=100), nullable=False),
        sa.Column('color', sa.String(length=7), nullable=False),
        sa.Column('manager_id', sa.BigInteger(), nullable=False),
        sa.Column('is_active', sa.Boolean(), nullable=False),
        sa.Column('created_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.Column('updated_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.ForeignKeyConstraint(['manager_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('manager_id'),
        sa.UniqueConstraint('name'),
        mysql_charset='utf8mb4',
        mysql_engine='InnoDB'
    )
    # Both sides of the users/teams cycle now exist.
    op.create_foreign_key('fk_users_team_id', 'users', 'teams', ['team_id'], ['id'])

    op.create_table('leads',
        sa.Column('id', sa.BigInteger(), nullable=False),
        sa.Column('phone_number', sa.String(length=16), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('source', sa.Enum('whatsapp', 'messenger'), nullable=False),
        sa.Column('chat_history', sa.JSON(), nullable=False),
        sa.Column('message_count', sa.BigInteger(), nullable=False),
        sa.Column('last_exchange_sequence', sa.BigInteger(), nullable=False),
        sa.Column('return_count', sa.Integer(), nullable=False),
        sa.Column('sales_status', sa.Enum('not_contacted', 'no_answer', 'contacted', 'interested', 'follow_up', 'not_interested', 'closed_won', 'closed_lost'), nullable=False),
        sa.Column('team_id', sa.BigInteger(), nullable=True),
        sa.Column('assigned_user_id', sa.BigInteger(), nullable=True),
        sa.Column('first_message_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.Column('last_message_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.Column('last_returned_at', mysql.DATETIME(fsp=6), nullable=True),
        sa.Column('converted_at', mysql.DATETIME(fsp=6), nullable=True),
        sa.Column('created_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.Column('updated_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.ForeignKeyConstraint(['assigned_user_id'], ['users.id']),
        sa.ForeignKeyConstraint(['team_id'], ['teams.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('phone_number'),
        mysql_charset='utf8mb4',
        mysql_engine='InnoDB'
    )
    with op.batch_alter_table('leads', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_leads_converted_at'), ['converted_at'], unique=False)
        batch_op.create_index('ix_leads_owner_status_converted', ['assigned_user_id', 'sales_status', 'converted_at'], unique=False)
        batch_op.create_index(batch_op.f('ix_leads_sales_status'), ['sales_status'], unique=False)
        batch_op.create_index('ix_leads_team_status_converted', ['team_id', 'sales_status', 'converted_at'], unique=False)

    op.create_table('activities',
        sa.Column('id', sa.BigInteger(), nullable=False),
        sa.Column('lead_id', sa.BigInteger(), nullable=False),
        sa.Column('user_id', sa.BigInteger(), nullable=True),
        sa.Column('type', sa.Enum('phone_call', 'whatsapp_message', 'messenger_message', 'meeting', 'demo', 'note', 'other', 'lead_created', 'lead_returned', 'lead_claimed', 'lead_assigned', 'lead_released', 'sales_status_changed', 'booking_created', 'booking_rescheduled', 'booking_cancelled', 'booking_completed', 'booking_no_show', 'lead_converted', 'task_completed'), nullable=False),
        sa.Column('outcome', sa.String(length=150), nullable=True),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('metadata', sa.JSON(none_as_null=True), nullable=True),
        sa.Column('occurred_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.Column('deleted_at', mysql.DATETIME(fsp=6), nullable=True),
        sa.Column('created_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.Column('updated_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.ForeignKeyConstraint(['lead_id'], ['leads.id']),
        sa.ForeignKeyConstraint(['user_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
        mysql_charset='utf8mb4',
        mysql_engine='InnoDB'
    )
    with op.batch_alter_table('activities', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_activities_lead_id'), ['lead_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_activities_user_id'), ['user_id'], unique=False)

    op.create_table('bookings',
        sa.Column('id', sa.BigInteger(), nullable=False),
        sa.Column('lead_id', sa.BigInteger(), nullable=False),
        sa.Column('assigned_user_id', sa.BigInteger(), nullable=True),
        sa.Column('created_by', sa.BigInteger(), nullable=True),
        sa.Column('external_booking_id', sa.String(length=150), nullable=True),
        sa.Column('type', sa.Enum('call', 'meeting'), nullable=False),
        sa.Column('source', sa.Enum('ai_agent', 'manual'), nullable=False),
        sa.Column('status', sa.Enum('scheduled', 'completed', 'cancelled', 'no_show'), nullable=False),
        sa.Column('start_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('outcome', sa.Text(), nullable=True),
        sa.Column('completed_at', mysql.DATETIME(fsp=6), nullable=True),
        sa.Column('created_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.Column('updated_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.ForeignKeyConstraint(['assigned_user_id'], ['users.id']),
        sa.ForeignKeyConstraint(['created_by'], ['users.id']),
        sa.ForeignKeyConstraint(['lead_id'], ['leads.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('external_booking_id'),
        mysql_charset='utf8mb4',
        mysql_engine='InnoDB'
    )
    with op.batch_alter_table('bookings', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_bookings_created_by'), ['created_by'], unique=False)
        batch_op.create_index(batch_op.f('ix_bookings_lead_id'), ['lead_id'], unique=False)
        batch_op.create_index('ix_bookings_owner_status_start', ['assigned_user_id', 'status', 'start_at'], unique=False)

    op.create_table('tasks',
        sa.Column('id', sa.BigInteger(), nullable=False),
        sa.Column('lead_id', sa.BigInteger(), nullable=True),
        sa.Column('assigned_user_id', sa.BigInteger(), nullable=True),
        sa.Column('created_by', sa.BigInteger(), nullable=False),
        sa.Column('title', sa.String(length=200), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('priority', sa.Enum('low', 'normal', 'high'), nullable=False),
        sa.Column('status', sa.Enum('pending', 'in_progress', 'completed', 'cancelled'), nullable=False),
        sa.Column('due_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.Column('completed_at', mysql.DATETIME(fsp=6), nullable=True),
        sa.Column('created_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.Column('updated_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.ForeignKeyConstraint(['assigned_user_id'], ['users.id']),
        sa.ForeignKeyConstraint(['created_by'], ['users.id']),
        sa.ForeignKeyConstraint(['lead_id'], ['leads.id']),
        sa.PrimaryKeyConstraint('id'),
        mysql_charset='utf8mb4',
        mysql_engine='InnoDB'
    )
    with op.batch_alter_table('tasks', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_tasks_created_by'), ['created_by'], unique=False)
        batch_op.create_index(batch_op.f('ix_tasks_lead_id'), ['lead_id'], unique=False)
        batch_op.create_index('ix_tasks_owner_status_due', ['assigned_user_id', 'status', 'due_at'], unique=False)

    op.create_table('notifications',
        sa.Column('id', sa.BigInteger(), nullable=False),
        sa.Column('user_id', sa.BigInteger(), nullable=False),
        sa.Column('lead_id', sa.BigInteger(), nullable=True),
        sa.Column('booking_id', sa.BigInteger(), nullable=True),
        sa.Column('task_id', sa.BigInteger(), nullable=True),
        sa.Column('type', sa.Enum('unclaimed_lead', 'unclaimed_booking', 'assignment', 'reassignment', 'lead_returned', 'closed_lead_returned', 'assigned_ai_booking', 'booking_rescheduled', 'booking_cancelled', 'booking_reminder', 'task_assigned', 'task_overdue'), nullable=False),
        sa.Column('title', sa.String(length=150), nullable=False),
        sa.Column('message', sa.Text(), nullable=False),
        sa.Column('deduplication_key', sa.String(length=255), nullable=False),
        sa.Column('read_at', mysql.DATETIME(fsp=6), nullable=True),
        sa.Column('created_at', mysql.DATETIME(fsp=6), nullable=False),
        sa.ForeignKeyConstraint(['booking_id'], ['bookings.id']),
        sa.ForeignKeyConstraint(['lead_id'], ['leads.id']),
        sa.ForeignKeyConstraint(['task_id'], ['tasks.id']),
        sa.ForeignKeyConstraint(['user_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('deduplication_key'),
        mysql_charset='utf8mb4',
        mysql_engine='InnoDB'
    )
    with op.batch_alter_table('notifications', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_notifications_booking_id'), ['booking_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_notifications_lead_id'), ['lead_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_notifications_task_id'), ['task_id'], unique=False)
        batch_op.create_index('ix_notifications_user_read', ['user_id', 'read_at'], unique=False)



def downgrade():
    raise NotImplementedError('Downgrading the initial revision would delete CRM data.')
