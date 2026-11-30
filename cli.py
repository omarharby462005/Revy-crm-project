from datetime import timedelta
from hashlib import sha256

import click
from flask import current_app
from flask.cli import with_appcontext
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session
from werkzeug.security import generate_password_hash

from extensions import db
from models import Activity, Booking, Notification, Task, Team, User
from services.lead_ingestion import ExchangeError, ingest_exchange
from utils.datetime_utils import to_utc_storage, utc_now
from utils.email_utils import normalize_username


@click.command("create-admin")
@click.option("--name", prompt=True)
@click.option("--username", "--email", "email", prompt="Username")
@with_appcontext
def create_admin(name, email):
    """Create the initial administrator."""
    name, email = name.strip(), normalize_username(email)
    if not name or len(name) > 150:
        raise click.ClickException("Name must contain 1 to 150 characters.")
    if not email or len(email) > 255:
        raise click.ClickException("Enter a username of 1 to 255 characters.")
    password = click.prompt("Password", hide_input=True, confirmation_prompt=True)
    if not password:
        raise click.ClickException("Password is required.")

    # One bootstrap at a time per database without adding a bookkeeping table.
    lock_name = sha256(f"revy:create-admin:{db.engine.url.database}".encode()).hexdigest()
    lock = {"name": lock_name}
    with db.engine.connect() as connection:
        acquired = connection.scalar(text("SELECT GET_LOCK(:name, 5)"), lock)
        connection.commit()
        if acquired != 1:
            raise click.ClickException("Administrator bootstrap is busy. Try again.")

        try:
            with Session(connection) as session:
                if session.scalar(select(User.id).where(User.role == "admin").limit(1)) is not None:
                    raise click.ClickException("An administrator already exists.")
                session.add(User(name=name, email=email, role="admin", password_hash=generate_password_hash(password)))
                session.commit()
        except IntegrityError as exc:
            raise click.ClickException("An account with this username already exists.") from exc
        finally:
            connection.execute(text("SELECT RELEASE_LOCK(:name)"), lock)
    click.echo("Initial administrator created.")


@click.command("seed-dev")
@with_appcontext
def seed_dev():
    """Insert synthetic fixtures into an explicitly enabled development database."""
    if not current_app.config["ENABLE_DEV_SEED"]:
        raise click.ClickException("Development fixtures require CRM_ENABLE_DEV_SEED=1.")
    if db.session.scalar(select(User.id).where(User.role == "admin", User.is_active).limit(1)) is None:
        raise click.ClickException("Create the initial administrator before seeding.")

    password = click.prompt("Development password", hide_input=True, confirmation_prompt=True)
    if not password:
        raise click.ClickException("Password is required.")

    now = utc_now()
    observed_at = to_utc_storage(now)
    start_at = to_utc_storage(now + timedelta(days=1))
    manager = User(
        name="مدير تجريبي",
        email="dev.manager@example.invalid",
        role="manager",
        password_hash=generate_password_hash(password),
    )
    team = Team(name="فريق تجريبي", color="#4F46E5", manager=manager)
    salesperson = User(
        name="موظف تجريبي",
        email="dev.sales@example.invalid",
        role="salesperson",
        team=team,
        password_hash=generate_password_hash(password),
    )
    try:
        lead, accepted = ingest_exchange(synthetic_exchange("+201000000001", 1, now))
        if not accepted:
            raise ExchangeError("A development fixture conflicts with existing data.")
    except ExchangeError:
        db.session.rollback()
        raise click.ClickException("A development fixture conflicts with existing data. No fixtures were written.") from None
    lead.description = "بيانات تجريبية"
    lead.team = team
    lead.assigned_user = salesperson
    lead.converted_at = observed_at
    booking = Booking(lead=lead, assigned_user=salesperson, creator=salesperson, type="call", source="manual", start_at=start_at)
    activity = Activity(lead=lead, user=salesperson, type="note", description="ملاحظة تجريبية", occurred_at=observed_at)
    task = Task(lead=lead, assigned_user=salesperson, creator=manager, title="متابعة تجريبية", due_at=start_at)
    notification = Notification(
        user=salesperson,
        lead=lead,
        task=task,
        type="task_assigned",
        title="مهمة تجريبية",
        message="لديك مهمة جديدة",
        deduplication_key="dev-fixture:task-assigned",
    )

    db.session.add_all([booking, activity, notification])
    try:
        # Insert the manager and team before linking the manager back to the team.
        db.session.flush()
        manager.team_id = team.id
        from services.membership_service import sync_membership

        db.session.flush()
        sync_membership(manager, at=observed_at)
        sync_membership(salesperson, at=observed_at)
        db.session.commit()
    except IntegrityError as exc:
        db.session.rollback()
        raise click.ClickException("A development fixture conflicts with existing data. No fixtures were written.") from exc
    click.echo("Development fixtures created.")


def synthetic_exchange(phone, sequence, timestamp, source="whatsapp"):
    return {
        "phone_number": phone,
        "exchange_sequence": sequence,
        "source": source,
        "messages": [
            {"sender": "lead", "content": "مرحبًا", "timestamp": timestamp.isoformat()},
            {"sender": "bot", "content": "أهلًا بك", "timestamp": timestamp.isoformat()},
        ],
    }


@click.command("seed-exchange")
@click.argument("phone")
@click.option("--sequence", type=int, default=1, show_default=True)
@click.option("--source", type=click.Choice(("whatsapp", "messenger")), default="whatsapp")
@with_appcontext
def seed_exchange(phone, sequence, source):
    """Generate a synthetic exchange for a dedicated development phone."""
    if not current_app.config["ENABLE_DEV_SEED"]:
        raise click.ClickException("Development fixtures require CRM_ENABLE_DEV_SEED=1.")
    try:
        _, accepted = ingest_exchange(synthetic_exchange(phone, sequence, utc_now(), source))
        db.session.commit()
    except ExchangeError as exc:
        db.session.rollback()
        raise click.ClickException(str(exc)) from None
    click.echo("Synthetic exchange accepted." if accepted else "Exchange already accepted.")


@click.command("seed-booking")
@click.argument("phone")
@click.argument("external_id")
@click.argument("kind", type=click.Choice(("call", "meeting")))
@click.argument("appointment")
@click.option("--description", default="")
@with_appcontext
def seed_booking(phone, external_id, kind, appointment, description):
    """Simulate a confirmed AI appointment for an existing development customer."""
    from services.booking_service import ingest_ai_booking
    from services.lead_service import LeadChangeError

    if not current_app.config["ENABLE_DEV_SEED"]:
        raise click.ClickException("Development fixtures require CRM_ENABLE_DEV_SEED=1.")
    try:
        _, accepted = ingest_ai_booking(phone, external_id, kind, appointment, description)
        db.session.commit()
    except LeadChangeError as exc:
        db.session.rollback()
        raise click.ClickException(str(exc)) from None
    except OperationalError as exc:
        db.session.rollback()
        if exc.orig.args[0] not in (1205, 1213):
            raise
        raise click.ClickException("Another change is in progress. Retry the same confirmed booking.") from None
    click.echo("Synthetic booking accepted." if accepted else "Booking already accepted.")
