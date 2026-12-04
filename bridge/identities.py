"""A Matrix user's Bluesky identities, as in the Nostr bridge's ``[id`` and
the ActivityPub bridge's ``;id``.

A user may have several accounts (up to ``bridge.max_identities_per_user``;
bridge admins any number), each with its own handle and Profile Room. One
of them is *active*: the one that acts for them anywhere but in one of
their Profile Rooms, where that room's own identity does. They choose it
with ``]id <number|handle>``; until they do, it is their first.
"""

from __future__ import annotations

from fastapi import FastAPI

from bridge.repository import Account


async def active_account(app: FastAPI, matrix_user_id: str) -> Account | None:
    """The user's active identity: the one they chose, or their first."""
    return await app.state.repository.get_account_for_user(matrix_user_id)


async def acting_account(app: FastAPI, matrix_user_id: str, room_id: str) -> Account | None:
    """Who acts for the user in ``room_id``: the identity whose Profile
    Room it is, if it is one of theirs, and otherwise their active one."""
    repository = app.state.repository
    if room_id:
        own = await repository.get_account_for_profile_room(room_id)
        if own is not None and own.matrix_user_id == matrix_user_id:
            return own
    return await repository.get_account_for_user(matrix_user_id)


async def limit_problem(app: FastAPI, matrix_user_id: str, *, is_admin: bool) -> str | None:
    """Why the user may not have one more identity, or ``None``."""
    if is_admin:
        return None
    limit = app.state.config.bridge.max_identities_per_user
    if len(await app.state.repository.list_accounts_for_user(matrix_user_id)) >= limit:
        prefix = app.state.config.appservice.command_prefix
        return (
            f"You already have {limit} Bluesky identities, the most this server allows. "
            f'Run "{prefix}delete profile" in the Profile Room of one you no longer want first.'
        )
    return None


async def find_own(app: FastAPI, matrix_user_id: str, reference: str) -> Account | None:
    """One of the user's identities, by its number in ``]id`` (``2``) or
    its handle (``work``, ``work.example.org``, ``@work.example.org``)."""
    accounts = await app.state.repository.list_accounts_for_user(matrix_user_id)
    reference = reference.strip()
    if reference.isdigit():
        number = int(reference)
        return accounts[number - 1] if 1 <= number <= len(accounts) else None
    policy = app.state.handle_policy
    wanted = reference.lower().removeprefix("@").rstrip(".")
    label = policy.requested_label(matrix_user_id, reference)
    return next((a for a in accounts if a.label == label or policy.handle_for_label(a.label) == wanted), None)
