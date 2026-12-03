# Copyright (c) 2025-2026 Sunet.
# Contributor: Kristofer Hallin
#
# This file is part of Sunet Scribe.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import asyncio
import calendar

from datetime import UTC, datetime, timedelta
from typing import Optional

from auth.client import dn_in_list
from sqlalchemy import func, select, update
from utils.log import get_logger

from db.group import group_monthly_usage
from db.job import job_remove
from db.models import (
    Customer,
    Group,
    GroupUserLink,
    Job,
    JobResult,
    JobStatusEnum,
    JobType,
    User,
)
from db.session import get_async_session
from utils.crypto import (
    generate_rsa_keypair,
    serialize_private_key_to_pem,
    serialize_public_key_to_pem,
)
from utils.notifications import notifications
from utils.realms import csv_has
from utils.settings import get_settings

settings = get_settings()
log = get_logger()


async def user_create(
    username: str,
    realm: str,
    user_id: Optional[str] = None,
    email: Optional[str] = None,
    login: bool = False,
) -> dict:
    """
    Create a new user in the database.

    Parameters:
        username (str): The username of the user.
        realm (str): The realm/domain of the user.
        user_id (Optional[str]): The unique identifier of the user.
        login (bool): This is an actual sign-in (the OIDC callback), so
            last_login is set.  Every authenticated request comes through
            here too (verify_user), and stamping last_login on each of them
            turned every read into a write.

    Returns:
        dict: The created user as a dictionary.
    """

    if not user_id or not realm:
        raise ValueError("user_id and realm must be provided")

    async with get_async_session() as session:
        result = await session.execute(
            select(User).where((User.user_id == user_id) | (User.username == username))
        )
        user = result.scalars().first()

        if user:
            if email != "" and user.email == "":
                user.email = email

            if user.deleted:
                user.deleted = False
                log.info(
                    f"User {user.user_id} was previously deleted, resetting deleted flag."
                )

            if login:
                user.last_login = datetime.now(UTC).replace(tzinfo=None)

            result = user.as_dict()
            result["created"] = False

            return result

        user = User(
            username=username,
            realm=realm,
            user_id=user_id,
            transcribed_seconds=0,
            last_login=datetime.now(UTC).replace(tzinfo=None),
            email=email,
        )

        log.info(f"User {user_id} created with realm {realm}.")

        session.add(user)

        result = user.dict()
        result["created"] = True

        return result


async def notify_new_user_created(user: dict) -> None:
    """Send new-user notification emails to admins for the given user."""

    realm = user.get("realm", "")
    user_id = user.get("user_id", "")
    username = user.get("username", "")

    admins = await users_admin_domains_from_realm(realm)

    for admin in admins:
        if not admin["admin"]:
            continue

        if admin_email := await user_get_notifications(admin["user_id"], "user"):
            if await asyncio.to_thread(
                notifications.notification_sent_record_exists,
                admin["user_id"], user_id, "user_creation",
            ):
                continue

            notifications.send_new_user_created(admin_email, username)
            await asyncio.to_thread(
                notifications.notification_sent_record_add,
                admin["user_id"], user_id, "user_creation",
            )
            log.info(f"Sent new user creation notification to admin {admin_email}")


async def user_delete(username: str) -> bool:
    """
    Soft-delete a user by setting the deleted flag.

    Parameters:
        username (str): The username of the user to delete.

    Returns:
        bool: True if the user was soft-deleted, False if not found.
    """

    async with get_async_session() as session:
        result = await session.execute(
            select(User).where(User.username == username)
        )
        user = result.scalars().first()

        if not user:
            return False

        user.deleted = True
        user.active = False
        user.admin = False
        user.bofh = False
        user.encryption_settings = False
        user.private_key = None
        user.public_key = None
        user.notifications = None

        # Remove files and job results for the deleted user
        job_result = await session.execute(
            select(Job).where(Job.user_id == user.user_id)
        )
        jobs = job_result.scalars().all()
        for job in jobs:
            from db.job import job_remove

            await job_remove(job.uuid)

        log.info(f"User {user.user_id} soft-deleted.")

        return True


async def user_exists(username: str) -> bool:
    """
    Check if a user exists by user_id.

    Parameters:
        username (str): The username of the user.

    Returns:
        bool: True if the user exists, False otherwise.
    """
    async with get_async_session() as session:
        result = await session.execute(
            select(User).where(User.username == username)
        )
        user = result.scalars().first()

        return user is not None


async def user_get_from_job(job_id: str) -> Optional[User]:
    """
    Get a user by job_user_id.

    Parameters:
        job_id (str): The job ID.

    Returns:
        Optional[User]: The user associated with the job, or None if not found.
    """
    async with get_async_session() as session:
        result = await session.execute(
            select(Job).where(Job.uuid == job_id)
        )
        job = result.scalars().first()
        if not job:
            return None

        result = await session.execute(
            select(User).where(User.user_id == job.user_id)
        )
        user = result.scalars().first()

        if user is None and dn_in_list(job.user_id):
            return job.user_id

        return user.as_dict()["user_id"] if user else None


async def user_get_username_from_job(job_id: str) -> Optional[User]:
    """
    Get a user by job_user_id.

    Parameters:
        job_id (str): The job ID.

    Returns:
        Optional[User]: The user associated with the job, or None if not found.
    """
    async with get_async_session() as session:
        result = await session.execute(
            select(Job).where(Job.uuid == job_id)
        )
        job = result.scalars().first()
        if not job:
            return None

        result = await session.execute(
            select(User).where(User.user_id == job.user_id)
        )
        user = result.scalars().first()

        return user.as_dict()["username"] if user else None


async def user_get(
    user_id: Optional[str] = "", username: Optional[str] = ""
) -> Optional[User]:
    """
    Get a user by user_id.

    Parameters:
        user_id (Optional[str]): The user ID.
        username (Optional[str]): The username.

    Returns:
        Optional[User]: The user associated with the user_id, or None if not found.
    """

    if not user_id and not username:
        return {}

    async with get_async_session() as session:
        if user_id:
            result = await session.execute(
                select(User).where(User.user_id == user_id)
            )
        else:
            result = await session.execute(
                select(User).where(User.username == username)
            )

        user = result.scalars().first()

        return user.as_dict()


async def user_get_private_key(user_id: str) -> Optional[str]:
    """
    Get a users private key.

    Parameters:
        user_id (str): The user ID.

    Returns:
        Optional[str]: The user's private key, or None if not found.
    """
    log.info(f"Fetching private key for user {user_id}")

    user = await user_get(user_id)
    if not user or not user.get("private_key"):
        return None
    return user["private_key"].encode("utf-8")


async def user_private_key_upgrade(user_id: str, old_pem: str, new_pem: str) -> bool:
    """
    Replace a user's stored private key with the same key in a newer format.

    Compare-and-set on the old value: if the user has reset or replaced their
    encryption since the key was read, nothing is written.

    Returns:
        bool: True if the row was updated.
    """

    async with get_async_session() as session:
        result = await session.execute(
            update(User)
            .where(User.user_id == user_id, User.private_key == old_pem)
            .values(private_key=new_pem)
        )
        await session.commit()

    if result.rowcount:
        log.info(f"Upgraded private key format for user {user_id}")
    return bool(result.rowcount)


async def user_get_public_key(user_id: str) -> Optional[str]:
    """
    Get a users public key.

    Parameters:
        user_id (str): The user ID.

    Returns:
        Optional[str]: The user's public key, or None if not found.
    """

    user = await user_get(user_id)
    if not user or not user.get("public_key"):
        return None
    return user["public_key"].encode("utf-8")


async def user_get_all(realm) -> list:
    """
    Get all users in a realm or list of realms.

    Parameters:
        realm: The realm(s) to filter users by. Use "*" to get all users,
               or pass a list of realm strings.

    Returns:
        list: A list of users in the specified realm(s).
    """
    async with get_async_session() as session:
        if realm == "*":
            stmt = (
                select(User, Group)
                .outerjoin(GroupUserLink, GroupUserLink.user_id == User.id)
                .outerjoin(Group, Group.id == GroupUserLink.group_id)
            )
        elif isinstance(realm, list):
            stmt = (
                select(User, Group)
                .outerjoin(GroupUserLink, GroupUserLink.user_id == User.id)
                .outerjoin(Group, Group.id == GroupUserLink.group_id)
                .where(User.realm.in_(realm))
            )
        else:
            stmt = (
                select(User, Group)
                .outerjoin(GroupUserLink, GroupUserLink.user_id == User.id)
                .outerjoin(Group, Group.id == GroupUserLink.group_id)
                .where(User.realm == realm)
            )

        result = await session.execute(stmt)
        rows = result.all()

        group_map = {}

        # Pre-fetch customers for numeric usernames to avoid N+1 queries
        numeric_usernames = {
            row[0].username for row in rows if row[0].username.isdigit()
        }
        customer_name_map = {}
        if numeric_usernames:
            cust_result = await session.execute(
                select(Customer.partner_id, Customer.name)
                .where(Customer.partner_id.in_(numeric_usernames))
            )
            customer_rows = cust_result.all()
            customer_name_map = {c.partner_id: c.name for c in customer_rows}

        for row in rows:
            user_dict = row[0].as_dict()
            group_name = row[1].name if row[1] else ""

            if user_dict["username"] == "api_user" or user_dict.get("deleted"):
                continue
            elif user_dict["username"].isdigit():
                if user_dict["username"] in customer_name_map:
                    user_dict["username"] = (
                        "(REACH) " + customer_name_map[user_dict["username"]]
                    )

            if user_dict["id"] in group_map:
                group_map[user_dict["id"]]["groups"] += ", " + group_name
            else:
                group_map[user_dict["id"]] = user_dict
                group_map[user_dict["id"]]["groups"] = group_name

        result = list(group_map.values())

        return result


async def user_get_quota_left(user_id: str) -> bool:
    """
    Check whether a user's group has transcription quota left this month.

    Usage is the group's total for the current month, not the user's own.
    A user in no group, or in a group without a quota, is unlimited.

    Parameters:
        user_id (str): The user ID.

    Returns:
        bool: True if the user has quota left, False otherwise.
    """

    async with get_async_session() as session:
        usage = group_monthly_usage()
        result = await session.execute(
            select(
                Group.quota_seconds,
                func.coalesce(usage.c.used_seconds, 0),
            )
            .join(GroupUserLink, GroupUserLink.group_id == Group.id)
            .join(User, User.id == GroupUserLink.user_id)
            .outerjoin(usage, usage.c.group_id == Group.id)
            .where(User.user_id == user_id)
        )
        rows = result.all()

    if not rows:
        return True

    for quota_seconds, used_seconds in rows:
        if not quota_seconds:
            return True

        if used_seconds < quota_seconds:
            return True

    return False


async def user_update(
    user_id: str,
    transcribed_seconds: Optional[str] = "",
    active: Optional[bool] = None,
    admin: Optional[bool] = None,
    admin_domains: Optional[str] = None,
    encryption_settings: Optional[bool] = None,
    encryption_password: Optional[str] = None,
    reset_encryption: Optional[bool] = False,
    notifications_str: Optional[str] = None,
    email: Optional[str] = None,
    reset_manual: Optional[bool] = False,
    dark_mode: Optional[str] = None,
) -> dict:
    """
    Update a user in the database.

    Parameters:
        user_id (str): The user ID.
        transcribed_seconds (Optional[str]): The number of transcribed seconds to add.
        active (Optional[bool]): The active status to set.
        admin (Optional[bool]): The admin status to set.
        admin_domains (Optional[str]): The admin domains to set.
        encryption_settings (Optional[bool]): Whether to enable encryption settings.
        encryption_password (Optional[str]): The password for encryption.
        reset_encryption (Optional[bool]): Whether to reset encryption settings.

    Returns:
        dict: The updated user as a dictionary.
    """

    async with get_async_session() as session:
        result = await session.execute(
            select(User)
            .where(User.user_id == user_id)
            .with_for_update()
        )
        user = result.scalars().first()

        if not user:
            return {}

        jobs_to_remove: list[str] = []

        # Not last_login: this is called for the worker's transcribed
        # seconds and for admin changes, neither of which is the user
        # signing in.  That is set by user_create(login=True).

        if transcribed_seconds:
            user.transcribed_seconds += float(transcribed_seconds)

        if reset_manual:
            log.info(f"Resetting manual override flags for user {user.user_id}")
            user.manually_activated = False
            user.manually_deactivated = False
            user.manually_set_notifications = False

        if active is not None:
            log.info(f"Setting user {user.user_id} active status to {active}")
            user.active = active

            # Track manual activation/deactivation so auto-provisioning rules don't override it
            if not active:
                user.manually_deactivated = True
                user.manually_activated = False
            else:
                user.manually_deactivated = False
                user.manually_activated = True

            if (
                user.email != ""
                and user.email is not None
                and user.active
                and not await asyncio.to_thread(
                    notifications.notification_sent_record_exists,
                    user.user_id, user.user_id, "account_activated",
                )
            ):
                notifications.notification_send_account_activated(user.email)
                await asyncio.to_thread(
                    notifications.notification_sent_record_add,
                    user.user_id, user.user_id, "account_activated",
                )

        if admin is not None:
            log.info(f"Setting user {user.user_id} admin status to {admin}")
            user.admin = admin

        if admin_domains is not None:
            log.info(f"Setting user {user.user_id} admin domains to {admin_domains}")
            user.admin_domains = admin_domains

        if encryption_settings and encryption_password != "":
            log.info(f"Updating encryption settings for user {user.user_id}")

            user.encryption_settings = True

            # Generate RSA key pair: several tenths of a second of CPU for a
            # 4096-bit key, so in a thread rather than on the loop.
            private_key, public_key = await asyncio.to_thread(
                generate_rsa_keypair, key_size=settings.CRYPTO_KEY_SIZE
            )

            # Serialize keys to PEM format
            serialized_private_key = serialize_private_key_to_pem(
                private_key, encryption_password.encode("utf-8")
            )
            serialized_public_key = serialize_public_key_to_pem(public_key)

            # Store keys as UTF-8 strings
            user.private_key = serialized_private_key.decode("utf-8")
            user.public_key = serialized_public_key.decode("utf-8")

        if reset_encryption:
            # Wipe the keys and disable encryption
            log.info(f"Resetting encryption settings for user {user.user_id}")

            user.encryption_settings = False
            user.private_key = None
            user.public_key = None

            # Remove all files encrypted with the previous key.  Only noted
            # here: job_remove() writes in a session of its own, which on a
            # database with one writer at a time (SQLite) waits for this
            # session's lock until it times out.  They are removed once this
            # session has committed.
            job_result = await session.execute(
                select(Job.uuid).where(Job.user_id == user.user_id)
            )
            jobs_to_remove = list(job_result.scalars().all())

        if email:
            log.info(f"Updating email for user {user.user_id} to {email}")
            user.email = email

            if email != "" and email is not None:
                notifications.send_email_verification(email)

        if notifications_str is not None:
            log.info(
                f"Updating notifications for user {user.user_id} to {notifications_str}"
            )
            user.notifications = notifications_str
            user.manually_set_notifications = True

        if dark_mode is not None:
            user.dark_mode = dark_mode

        log.info(
            f"User {user.user_id} updated: "
            + f"transcribed_seconds={user.transcribed_seconds}, "
            + f"active={user.active}, admin={user.admin}",
        )

        updated = user.as_dict() if user else {}

    # The session has committed: the keys are gone, so what was encrypted with
    # them can go too.  One that fails is logged and left to the cleanup of old
    # jobs, so that the reset itself is not undone half way.
    for uuid in jobs_to_remove:
        try:
            await job_remove(uuid)
        except Exception:
            log.error(
                f"Could not remove job {uuid} after resetting encryption",
                exc_info=True,
            )

    return updated


async def user_get_email(user_id: str) -> Optional[str]:
    """
    Get a user's email by user_id.

    Parameters:
        user_id (str): The user ID.

    Returns:
        Optional[str]: The email associated with the user_id, or None if not found.
    """

    async with get_async_session() as session:
        result = await session.execute(
            select(User).where(User.user_id == user_id)
        )
        user = result.scalars().first()

        return user.email if user else None


async def get_username_from_id(user_id: str) -> Optional[str]:
    """
    Get a username by user_id.

    Parameters:
        user_id (str): The user ID.

    Returns:
        Optional[str]: The username associated with the user_id, or None if not found.
    """

    async with get_async_session() as session:
        result = await session.execute(
            select(User).where(User.user_id == user_id)
        )
        user = result.scalars().first()

    return user.username if user else None


async def users_statistics(
    group_id: Optional[str] = "",
    realm: Optional[str] = "",
    days: Optional[int] = 30,
    user_id: Optional[str] = "",
) -> dict:
    """
    Get user statistics for the last 'days' days.
    Shows customer names instead of usernames when available.

    Parameters:
        group_id (Optional[str]): The group ID to filter users by.
        realm (Optional[str]): The realm/domain to filter users by.
        days (Optional[int]): The number of days to look back for statistics.
        user_id (Optional[str]): The user ID of the requesting user.

    Returns:
        dict: A dictionary containing user statistics.
    """

    async with get_async_session() as session:
        result = await session.execute(
            select(User).where(User.user_id == user_id)
        )
        user = result.scalars().first()
        user_domains = (
            [d.strip() for d in user.admin_domains.split(",")]
            if user and user.admin_domains
            else []
        )

        if group_id == 0:
            if realm == "*":
                users_result = await session.execute(select(User))
                users = users_result.scalars().all()
            else:
                users_result = await session.execute(
                    select(User).where(User.realm.in_(user_domains))
                )
                users = users_result.scalars().all()
        else:
            if realm == "*":
                group_result = await session.execute(
                    select(Group).where(Group.id == group_id)
                )
                group = group_result.scalars().first()
            else:
                if not user_domains:
                    return {
                        "total_users": 0,
                        "active_users": [],
                        "transcribed_files": 0,
                        "transcribed_files_last_month": 0,
                        "total_transcribed_minutes": 0,
                        "total_transcribed_minutes_last_month": 0,
                        "transcribed_minutes_per_day": {},
                        "transcribed_minutes_per_day_previous_month": {},
                        "transcribed_minutes_per_user": {},
                        "job_queue": {},
                    }
                group_result = await session.execute(
                    select(Group)
                    .where(Group.id == group_id)
                    .where(Group.realm.in_(user_domains))
                )
                group = group_result.scalars().first()

            if not group:
                return {
                    "total_users": 0,
                    "active_users": [],
                    "transcribed_files": 0,
                    "transcribed_files_last_month": 0,
                    "total_transcribed_minutes": 0,
                    "total_transcribed_minutes_last_month": 0,
                    "transcribed_minutes_per_day": {},
                    "transcribed_minutes_per_day_previous_month": {},
                    "transcribed_minutes_per_user": {},
                    "job_queue": {},
                }

            # Need to load users via join since group.users would lazy-load
            link_result = await session.execute(
                select(User)
                .join(GroupUserLink, GroupUserLink.user_id == User.id)
                .where(GroupUserLink.group_id == group.id)
            )
            users = link_result.scalars().all()

        total_transcribed_minutes = 0
        total_transcribed_minutes_last_month = 0

        transcribed_files = 0
        transcribed_files_last_month = 0

        transcribed_minutes_per_user = {}
        transcribed_minutes_per_user_last_month = {}

        transcribed_minutes_per_day = {}
        transcribed_minutes_per_day_last_month = {}

        job_queue = []

        today = datetime.now(UTC).date()
        last_day = calendar.monthrange(today.year, today.month)[1]
        last_date_string = f"{today.year}-{today.month:02d}-{last_day}"
        last_date = datetime.fromisoformat(last_date_string).date()
        start_date = today.replace(day=1)

        date_range = [
            (start_date + timedelta(days=i)).isoformat()
            for i in range((last_date - start_date).days + 1)
        ]

        first_day_this_month = today.replace(day=1)
        last_day_prev_month = first_day_this_month - timedelta(days=1)
        first_day_prev_month = last_day_prev_month.replace(day=1)

        num_days_prev_month = last_day_prev_month.day

        date_range_prev_month = [
            (first_day_prev_month + timedelta(days=i)).isoformat()
            for i in range(num_days_prev_month)
        ]

        transcribed_minutes_per_day = {d: 0 for d in date_range}
        transcribed_minutes_per_day_last_month = {d: 0 for d in date_range_prev_month}

        # Batch-fetch all jobs for the relevant time window instead of N+1 per user
        user_ids = [user.user_id for user in users]
        if user_ids:
            jobs_result = await session.execute(
                select(Job)
                .where(
                    Job.user_id.in_(user_ids),
                    Job.job_type == JobType.TRANSCRIPTION,
                    Job.created_at >= first_day_prev_month,
                )
            )
            all_jobs = jobs_result.scalars().all()
        else:
            all_jobs = []

        # Build a mapping of user_id -> jobs
        jobs_by_user = {}
        for job in all_jobs:
            jobs_by_user.setdefault(job.user_id, []).append(job)

        # Pre-fetch customer names for numeric usernames
        numeric_usernames = {u.username for u in users if u.username.isdigit()}
        customer_name_map = {}
        if numeric_usernames:
            cust_result = await session.execute(
                select(Customer.partner_id, Customer.name)
                .where(Customer.partner_id.in_(numeric_usernames))
            )
            customer_rows = cust_result.all()
            customer_name_map = {c.partner_id: c.name for c in customer_rows}

        for user in users:
            user_jobs = jobs_by_user.get(user.user_id, [])

            if not user_jobs:
                continue

            if user.username.isdigit():
                display_name = "(REACH) " + customer_name_map.get(
                    user.username, user.username
                )
            else:
                display_name = user.username

            for job in user_jobs:
                job_date = job.created_at.date()
                job_date_str = job_date.isoformat()

                if job_date >= first_day_this_month:
                    if job.status in (JobStatusEnum.COMPLETED, JobStatusEnum.DELETED):
                        transcribed_files += 1
                        total_transcribed_minutes += job.transcribed_seconds / 60

                        if job_date_str in transcribed_minutes_per_day:
                            transcribed_minutes_per_day[job_date_str] += (
                                job.transcribed_seconds / 60
                            )

                        if display_name not in transcribed_minutes_per_user:
                            transcribed_minutes_per_user[display_name] = 0

                        transcribed_minutes_per_user[display_name] += (
                            job.transcribed_seconds / 60
                        )

                    if job.status in (
                        JobStatusEnum.UPLOADED,
                        JobStatusEnum.IN_PROGRESS,
                    ):
                        status = (
                            "transcribing"
                            if job.status == JobStatusEnum.IN_PROGRESS
                            else job.status.value
                        )

                        job_data = {
                            "status": status,
                            "created_at": str(job.created_at),
                            "updated_at": str(job.updated_at),
                            "job_id": job.uuid,
                            "username": display_name,
                        }

                        job_queue.append(job_data)
                elif first_day_prev_month <= job_date <= last_day_prev_month:
                    if job.status in (JobStatusEnum.COMPLETED, JobStatusEnum.DELETED):
                        transcribed_files_last_month += 1

                        total_transcribed_minutes_last_month += (
                            job.transcribed_seconds / 60
                        )

                        if job_date_str in transcribed_minutes_per_day_last_month:
                            transcribed_minutes_per_day_last_month[job_date_str] += (
                                job.transcribed_seconds / 60
                            )

                        if display_name not in transcribed_minutes_per_user_last_month:
                            transcribed_minutes_per_user_last_month[display_name] = 0

                        transcribed_minutes_per_user_last_month[display_name] += (
                            job.transcribed_seconds / 60
                        )

                    if job.status in (
                        JobStatusEnum.UPLOADED,
                        JobStatusEnum.IN_PROGRESS,
                    ):
                        status = (
                            "transcribing"
                            if job.status == JobStatusEnum.IN_PROGRESS
                            else job.status.value
                        )

                        job_data = {
                            "status": status,
                            "created_at": str(job.created_at),
                            "updated_at": str(job.updated_at),
                            "job_id": job.uuid,
                            "username": display_name,
                        }

                        job_queue.append(job_data)
                else:
                    log.debug(
                        f"Skipping job {job.uuid} for user {user.user_id}"
                        + f" with date {job_date_str}"
                    )

        return {
            "total_users": len(users),
            "active_users": [user.as_dict() for user in users],
            "transcribed_files": int(transcribed_files),
            "transcribed_files_last_month": int(transcribed_files_last_month),
            "total_transcribed_minutes": float(total_transcribed_minutes),
            "total_transcribed_minutes_last_month": float(
                total_transcribed_minutes_last_month
            ),
            "transcribed_minutes_per_day": transcribed_minutes_per_day,
            "transcribed_minutes_per_day_last_month": transcribed_minutes_per_day_last_month,
            "transcribed_minutes_per_user": transcribed_minutes_per_user,
            "transcribed_minutes_per_user_last_month": transcribed_minutes_per_user_last_month,
            "job_queue": job_queue,
        }


async def group_statistics(group_id: int, user_id: str, realm: str) -> dict:
    """
    Get group statistics for a user.

    Parameters:
        group_id (str): The group ID.
        user_id (str): The user ID of the requesting user.
        realm (str): The realm/domain to filter users by.

    Returns:
        dict: A dictionary containing group statistics.
    """

    stats = await users_statistics(group_id=group_id, user_id=user_id, realm=realm)

    condensed_stats = {
        "total_users": stats["total_users"],
        "transcribed_files": stats["transcribed_files"],
        "transcribed_files_last_month": stats["transcribed_files_last_month"],
        "total_transcribed_minutes": stats["total_transcribed_minutes"],
        "total_transcribed_minutes_last_month": stats[
            "total_transcribed_minutes_last_month"
        ],
    }

    return condensed_stats


async def user_get_notifications(user_id: str, notification: str) -> Optional[str]:
    """
    Get a user's notification settings by user_id.

    Parameters:
        user_id (str): The user ID.

    Returns:
        Optional[str]: The email associated with the user_id if the notification
        setting is enabled, or None if not found.
    """

    async with get_async_session() as session:
        result = await session.execute(
            select(User).where(User.user_id == user_id)
        )
        user = result.scalars().first()

        if not user.notifications:
            return None

        if notification in user.notifications.split(","):
            return user.email

        return None


async def users_admin_domains_from_realm(realm: str) -> list:
    """
    Get all users which have the realm in their list of admin_domains.

    Parameters:
        realm (str): The realm/domain to filter users by.

    Returns:
        list: A list of users which have the realm in their admin_domains.
    """

    async with get_async_session() as session:
        result = await session.execute(
            select(User).where(
                User.admin_domains.ilike(f"%{realm}%"),
                User.deleted == False,  # noqa: E712
            )
        )

        # The LIKE only narrows candidates; match whole entries.
        return [
            user.as_dict()
            for user in result.scalars().all()
            if csv_has(user.admin_domains, realm)
        ]
