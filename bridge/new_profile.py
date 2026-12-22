"""The widget's combined Create Profile (``/widget/api/new_profile``), as in
matrix-appservice-activitypub and matrix-appservice-nostr, and the
``]sync profile`` command.

One call creates the Bluesky identity (the default handle, or a chosen
one, as ``]create profile [handle]``) and its Profile Room: a new room, as
``]create profile`` makes, or an existing room of the user's, adopted as
``]link profile`` links one. Its name, avatar, banner and bio are set from
the user's global Matrix profile (``sync``, kept following it from then
on, see ``bridge.global_profile_sync``) or from what they chose.

An existing room is adopted only if it is marked as the user's own
profile room (MSC4501 ``profile_user_id`` naming exactly them), is not a
space, and they are joined and could rename it. The page invites the
bot that will run the room (``link_bot``: the user's domain bot when they
have one, else the primary bot, see ``bridge.domain_bots.bot_for_user``)
and raises its power first; the bridge joins as that bot, records the room
as its room, checks everything again itself, never trusting the page, and
leaves again if it refuses. A room the primary bot is in already stays
the primary bot's.

With ``dry_run`` nothing is touched: only what can be checked beforehand
is (the handle, the identity limit, the room). Creating the identity
registers its DID publicly and permanently, so that happens only after
every check has passed.
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request

from bridge.admins import is_admin
from bridge.chat import ensure_declaration
from bridge.commands import bot_mxid, notice
from bridge.danger import _room_kinds, _sender_controls_room
from bridge.domain_bots import bot_for_user, forget_room, record_room, room_bot
from bridge.global_profile_sync import (
    SYNCED_FIELDS,
    Applied,
    apply_to_room,
    global_profile,
    load_state,
    save_state,
    sync_now,
    turn_off,
    turn_on,
    wait_for_sibling_grant,
)
from bridge.handle_provisioning import HandleRejected, domain_handle_problem, matrix_name_problem, matrix_user_exists
from bridge.identities import limit_problem
from bridge.msc4501 import SOCIAL_PROFILE_USER_ID_STATE_TYPE
from bridge.onboarding import ensure_user_rooms
from bridge.pds import PdsError
from bridge.profile_rooms import bind_profile_room, create_profile_room
from bridge.repository import Account
from bridge.synapse_client import SynapseError
from bridge.third_party import may_use_bridge
from bridge.widget_answers import room_in

logger = logging.getLogger(__name__)

MAX_NAME_LENGTH = 64
MAX_BIO_LENGTH = 256


async def link_bot(app: FastAPI, user: str) -> str:
    """The bot the page invites into a room ``user`` adopts, and that runs
    it from then on: the one that runs the Profile Room the bridge would
    make for them (their domain bot when they have one, else the primary
    bot)."""
    return await bot_for_user(app, user)


class BadRequest(ValueError):
    """A malformed request (answered 400)."""


@dataclass(frozen=True)
class NewProfile:
    custom_id: str
    room_id: str
    sync: bool
    display_name: str | None
    bio: str | None
    avatar_mxc: str | None
    banner_mxc: str | None
    dry_run: bool


def _optional_text(body: dict[str, Any], key: str, limit: int) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise BadRequest(f"{key} must be a string or null.")
    value = value.strip()
    if len(value) > limit:
        raise BadRequest(f"{key} can be at most {limit} characters.")
    return value


def _optional_mxc(body: dict[str, Any], key: str) -> str | None:
    value = body.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not value.startswith("mxc://") or len(value) > 255 or " " in value:
        raise BadRequest(f"{key} must be an mxc:// URI or null.")
    return value


def parse(body: dict[str, Any]) -> NewProfile:
    custom_id = body.get("custom_id") or ""
    if not isinstance(custom_id, str) or len(custom_id.split()) > 1:
        raise BadRequest("A handle has no spaces.")
    room_id = body.get("room_id") or ""
    if not isinstance(room_id, str) or (room_id and (room_in(room_id) != room_id or not room_id.startswith("!"))):
        raise BadRequest("room_id must be a room ID or empty.")
    sync = body.get("sync", False)
    dry_run = body.get("dry_run", False)
    if not isinstance(sync, bool) or not isinstance(dry_run, bool):
        raise BadRequest("sync and dry_run must be true or false.")
    display_name = _optional_text(body, "display_name", MAX_NAME_LENGTH)
    return NewProfile(
        custom_id=custom_id.strip(),
        room_id=room_id,
        sync=sync,
        display_name=display_name or None,
        bio=_optional_text(body, "bio", MAX_BIO_LENGTH),
        avatar_mxc=_optional_mxc(body, "avatar_mxc"),
        banner_mxc=_optional_mxc(body, "banner_mxc"),
        dry_run=dry_run,
    )


_FIELD_WORDS = {"display_name": "name", "avatar_mxc": "avatar", "banner_mxc": "banner", "bio": "bio"}


def _left_out(applied: Applied, where: str) -> str:
    """What a message adds about the fields that weren't set."""
    text = ""
    if applied.not_permitted:
        words = ", ".join(_FIELD_WORDS[name] for name in applied.not_permitted)
        text += f" You can't change the room's {words} {where} yourself, so I left it as it is."
    if applied.needs_power:
        text += f" I need a higher power level {where} to set " + ", ".join(applied.needs_power) + "."
    return text


def _answer(ok: bool, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": ok, "message": message, **{key: value for key, value in extra.items() if value}}


# what can be checked without touching anything


async def _identity_problem(app: FastAPI, user: str, wanted: NewProfile) -> tuple[str | None, str | None]:
    """``(problem, label)``: why the identity can't be created, if it can't,
    and the label it would have."""
    policy = app.state.handle_policy
    repository = app.state.repository
    if not await may_use_bridge(app, user):
        return "Only users who may use this bridge can create a profile.", None
    label = policy.requested_label(user, wanted.custom_id) if wanted.custom_id else policy.default_label(user)
    if label is None:
        return f"Your handles are always on {policy.user_domain(user)}.", None
    owned = await repository.list_accounts_for_user(user)
    existing = next((account for account in owned if account.label == label), None)
    if existing is not None:
        if existing.profile_room_id:
            return (
                f"You already have {policy.handle_for_label(label)}, with its Profile Room {existing.profile_room_id}.",
                label,
            )
        return None, label  # an identity without a room yet gets this one
    if owned:
        problem = await limit_problem(app, user, is_admin=await is_admin(app, user))
        if problem is not None:
            return problem, label
    claim = await repository.get_handle_claim(label)
    if claim is not None and claim.matrix_user_id != user:
        return f"'{policy.handle_for_label(label)}' is already another user's handle.", label
    rejection = policy.namespace_problem(user, label) or policy.check(label, user)
    if rejection is None and claim is None and policy.is_domain_label(label):
        rejection = await domain_handle_problem(app, user)
    if rejection is None and claim is None:
        rejection = await matrix_name_problem(
            policy, matrix_user_exists(app.state.synapse), matrix_user_id=user, label=label
        )
    if rejection is not None:
        return rejection.message, label
    return None, label


async def _room_problem(request: Request, room_id: str, bot: str) -> str | None:
    """What can be said about a room before ``bot`` is in it."""
    app = request.app
    if await _room_kinds(request, room_id):
        return "That room is already used by the bridge for something else, so it can't become your Profile Room."
    try:
        membership = (await app.state.synapse.get_room_state(room_id, "m.room.member", bot, as_user_id=bot)) or {}
    except SynapseError:
        membership = {}  # not in it yet: the room can't be read
    if membership.get("membership") == "ban":
        return f"{bot} is banned from that room. Unban it first."
    return None


async def _eligibility_problem(request: Request, user: str, room_id: str, bot: str) -> str | None:
    """With ``bot`` joined: whether the room may become ``user``'s Profile
    Room. Read from the room itself, never from the page."""
    app = request.app
    synapse = app.state.synapse
    try:
        create = await synapse.get_room_state(room_id, "m.room.create", as_user_id=bot) or {}
        marked = await synapse.get_room_state(room_id, SOCIAL_PROFILE_USER_ID_STATE_TYPE, as_user_id=bot) or {}
        member = await synapse.get_room_state(room_id, "m.room.member", user, as_user_id=bot) or {}
        encrypted = await synapse.get_room_state(room_id, "m.room.encryption", as_user_id=bot)
    except SynapseError:
        return "I couldn't read that room's settings."
    if create.get("type") == "m.space":
        return "A space can't be a Profile Room."
    if marked.get("user_id") != user:
        return "That room isn't marked as your own profile room, so it can't become your Profile Room."
    if member.get("membership") != "join":
        return "You need to be in that room."
    if encrypted:
        return "That room is encrypted, so I couldn't read what you post in it."
    if not await _sender_controls_room(request, room_id, user):
        return "You need enough power in that room to change its name."
    return await _room_problem(request, room_id, bot)


# creating


async def _create_identity(app: FastAPI, user: str, label: str) -> tuple[Account | None, str | None]:
    try:
        return await app.state.pds.create_account(user, label=label), None
    except HandleRejected as exc:
        return None, f"Can't create your Bluesky identity: {exc.rejection.message}"
    except PdsError as exc:
        logger.warning("new profile for %s failed: %s", user, exc.message)
        return None, "Couldn't register your identity just now. Please try again in a minute."


async def _leave(app: FastAPI, request: Request, room_id: str, bot: str) -> None:
    """Leave a room ``bot`` only joined to adopt it."""
    if await _room_kinds(request, room_id):
        return  # the bridge uses it for something already: stay
    if bot != bot_mxid(app.state.config):
        await forget_room(app, room_id)
    try:
        await app.state.synapse.leave_room(room_id, as_user_id=bot)
    except SynapseError:
        logger.info("Could not leave %s again", room_id, exc_info=True)


async def _primary_bot_joined(app: FastAPI, room_id: str) -> bool:
    """Whether the primary bot is in ``room_id`` (a room no domain bot is
    recorded for: otherwise asking as the primary bot asks as that bot)."""
    if room_bot(app, room_id) is not None:
        return False
    bot = bot_mxid(app.state.config)
    try:
        member = await app.state.synapse.get_room_state(room_id, "m.room.member", bot, as_user_id=bot)
    except SynapseError:
        return False  # not in it: the room can't be read
    return (member or {}).get("membership") == "join"


async def _adopting_bot(app: FastAPI, user: str, room_id: str) -> str:
    """The bot that adopts ``room_id`` for ``user``: ``link_bot``, unless the
    primary bot is in the room already, which then stays the bot there (as
    when a domain bot is invited where the primary bot is,
    ``bridge.appservice_routes``)."""
    bot = await link_bot(app, user)
    if bot != bot_mxid(app.state.config) and room_bot(app, room_id) != bot and await _primary_bot_joined(app, room_id):
        return bot_mxid(app.state.config)
    return bot


async def _finish_setup(app: FastAPI, account: Account) -> None:
    try:
        await ensure_declaration(app, account)
    except PdsError:
        logger.warning("Could not publish chat declaration for %s", account.did, exc_info=True)
    await ensure_user_rooms(app, account)


async def _store_sync(
    app: FastAPI, room_id: str, user: str, *, sync: bool, applied_global: dict[str, str | None], pending: dict[str, Any]
) -> None:
    state = await load_state(app, room_id) or {}
    state.update(on=sync, user=user)
    for name in SYNCED_FIELDS:
        state.pop(name, None)
    state.update(applied_global)
    if pending:
        state["pending"] = pending
    else:
        state.pop("pending", None)
    await save_state(app, room_id, state)


async def _global(app: FastAPI, user: str) -> dict[str, str | None]:
    try:
        return await global_profile(app, user)
    except SynapseError:
        logger.warning("Could not read the global profile of %s", user, exc_info=True)
        return {"display_name": None, "avatar_mxc": None, "banner_mxc": None}


async def new_profile(request: Request, user: str, wanted: NewProfile) -> dict[str, Any]:
    """The whole Create Profile. Returns the page's answer."""
    app = request.app
    problem, label = await _identity_problem(app, user, wanted)
    if problem is None and wanted.room_id:
        problem = await _room_problem(request, wanted.room_id, await link_bot(app, user))
    if problem is not None or label is None:
        return _answer(False, problem or "That can't be created.")
    if wanted.dry_run:
        return _answer(True, "")
    if wanted.room_id:
        return await _adopt(request, user, wanted, label)
    return await _create(request, user, wanted, label)


async def _create(request: Request, user: str, wanted: NewProfile, label: str) -> dict[str, Any]:
    app = request.app
    pds = app.state.pds
    account, problem = await _create_identity(app, user, label)
    if account is None:
        return _answer(False, problem or "")
    handle = pds.handle_of(account)
    if account.profile_room_id:
        return _answer(False, f"You already have {handle}, with its Profile Room {account.profile_room_id}.")
    profile = await _global(app, user)
    if wanted.sync:
        name, avatar, banner = profile["display_name"], profile["avatar_mxc"], profile["banner_mxc"]
    else:
        # Left out, as "]create profile" does: the global name and avatar.
        name = wanted.display_name or profile["display_name"]
        avatar = wanted.avatar_mxc or profile["avatar_mxc"]
        banner = wanted.banner_mxc
    try:
        account = await create_profile_room(
            app, account, name=name or user[1:].split(":", 1)[0], avatar_mxc=avatar, topic=wanted.bio or None
        )
    except SynapseError as exc:
        logger.warning("Could not create Profile Room for %s: %s", user, exc)
        return _answer(
            False, f"Your identity {handle} exists, but I couldn't create its Profile Room. Try again to retry."
        )
    room_id = account.profile_room_id or ""
    applied = await apply_to_room(app, room_id, {"banner_mxc": banner}, owner=user) if banner else Applied()
    done = {"display_name": name, "avatar_mxc": avatar, **({"banner_mxc": banner} if "banner_mxc" in applied.done else {})}
    await _store_sync(
        app, room_id, user, sync=wanted.sync,
        applied_global={key: value for key, value in done.items() if value == profile[key] and value is not None}
        if wanted.sync else {},
        pending={} if wanted.sync or not banner or "banner_mxc" in applied.done else {"banner_mxc": banner},
    )
    await _finish_setup(app, account)
    message = (
        f"Created your Bluesky identity {handle} and invited you to its Profile Room {room_id}. "
        "What you post there is published on Bluesky; the room's name, topic and avatar are your display "
        f"name, bio and avatar. Your profile: https://bsky.app/profile/{handle}"
    )
    return _answer(True, message, room_id=room_id, handle=handle, needs_power=applied.needs_power)


async def _adopt(request: Request, user: str, wanted: NewProfile, label: str) -> dict[str, Any]:
    app = request.app
    room_id = wanted.room_id
    bot = await _adopting_bot(app, user, room_id)
    primary = bot == bot_mxid(app.state.config)
    if primary:
        if room_bot(app, room_id):
            # An additional domain's bot is in it: the primary bot takes
            # over, as on its own invite (bridge.appservice_routes).
            await forget_room(app, room_id)
    else:
        # The user's domain bot runs it from now on, as it runs the Profile
        # Room the bridge makes for them: what is done there "as the bot"
        # is done as it. (Its invite may have recorded it already.)
        await record_room(app, room_id, bot)
    try:
        await app.state.synapse.join_room(room_id, as_user_id=bot)
    except SynapseError:
        logger.info("Could not join %s to adopt it", room_id, exc_info=True)
        if not primary:
            await forget_room(app, room_id)
        return _answer(False, f"I couldn't join that room. Invite {bot} to it first.")
    problem = await _eligibility_problem(request, user, room_id, bot)
    account = None
    if problem is None:
        account, problem = await _create_identity(app, user, label)
        if account is not None and account.profile_room_id:
            problem, account = f"You already have {app.state.pds.handle_of(account)}, with its Profile Room.", None
    if account is None:
        await _leave(app, request, room_id, bot)
        return _answer(False, problem or "That room can't become your Profile Room.")

    account = await bind_profile_room(app, account, room_id)
    await _finish_setup(app, account)
    profile = await _global(app, user)
    if wanted.sync:
        values = {name: profile[name] for name in SYNCED_FIELDS}
    else:
        # Left out: the room's own stays.
        values = {
            name: value
            for name, value in (
                ("display_name", wanted.display_name), ("avatar_mxc", wanted.avatar_mxc), ("banner_mxc", wanted.banner_mxc),
            )
            if value is not None
        }
    if wanted.bio is not None:
        values["bio"] = wanted.bio
    await wait_for_sibling_grant(app, room_id, values)
    applied = await apply_to_room(app, room_id, values, owner=user)
    await _store_sync(
        app, room_id, user, sync=wanted.sync,
        applied_global={
            name: profile[name] for name in SYNCED_FIELDS if wanted.sync and name in applied.done
        },
        pending={
            name: value for name, value in values.items()
            if name not in applied.done and not (wanted.sync and name in SYNCED_FIELDS)
        },
    )
    handle = app.state.pds.handle_of(account)
    # Said in the room too, as the other bridges do when they adopt a room.
    try:
        await app.state.synapse.send_message_event(room_id, {
            "msgtype": "m.notice",
            "body": f"This is now the Profile Room of @{handle}. What you post here is published on Bluesky.",
        }, as_user_id=bot)
    except SynapseError:
        logger.info("Could not say in %s that it is now a Profile Room", room_id, exc_info=True)
    message = f"Created your Bluesky identity {handle}. That room is now its Profile Room."
    message += _left_out(applied, "there")
    logger.info("%s adopted %s as the Profile Room of %s", user, room_id, account.did)
    return _answer(True, message, room_id=room_id, handle=handle, needs_power=applied.needs_power)


async def profile_sync_now(app: FastAPI, user: str, room_id: str = "") -> dict[str, Any]:
    """Re-apply what is stored for one of the user's Profile Rooms (their
    active identity's, unless ``room_id`` names another of theirs)."""
    repository = app.state.repository
    if room_id:
        account = await repository.get_account_for_profile_room(room_id)
        if account is None or account.matrix_user_id != user:
            return _answer(False, "That isn't one of your Profile Rooms.")
    else:
        account = await repository.get_account_for_user(user)
        if account is None or not account.profile_room_id:
            return _answer(False, "You need a Bluesky identity with a Profile Room first.")
    applied = await sync_now(app, account.profile_room_id)
    if applied.needs_power:
        return _answer(
            True, "I still need a higher power level to set " + ", ".join(applied.needs_power) + ".",
            needs_power=applied.needs_power,
        )
    if applied.failed:
        return _answer(False, "Some of your profile couldn't be updated. Try again shortly.")
    if applied.not_permitted:
        return _answer(True, "Your Profile Room is up to date." + _left_out(applied, "there"))
    return _answer(True, "Your Profile Room is up to date.")


# ]sync profile


async def handle_sync_profile(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """``sync profile [on|off]`` in a Profile Room: whether its name,
    avatar and banner follow its owner's global Matrix profile. Bare, says
    which. The owner's or a bridge admin's to change."""
    app = request.app
    p = app.state.config.appservice.command_prefix
    account = await app.state.repository.get_account_for_profile_room(room_id)
    if account is None:
        await notice(request, room_id, f'Run "{p}sync profile" in a Profile Room.')
        return
    if account.matrix_user_id != sender and not await is_admin(app, sender):
        await notice(request, room_id, "Only this Profile Room's owner or a bridge admin can do that.")
        return
    owner = account.matrix_user_id
    choice = argument.strip().lower()
    if not choice:
        on = bool((await load_state(app, room_id) or {}).get("on"))
        await notice(
            request, room_id,
            f"Profile sync is {'on' if on else 'off'} here: this room's name, avatar and banner "
            f"{'follow' if on else 'do not follow'} {owner}'s Matrix profile. "
            f'"{p}sync profile {"off" if on else "on"}" turns it {"off" if on else "on"}.',
        )
        return
    if choice == "off":
        await turn_off(app, room_id)
        await notice(request, room_id, "Profile sync is off. This room's name, avatar and banner stay as they are.")
        return
    if choice != "on":
        await notice(request, room_id, f"Usage: {p}sync profile [on|off]")
        return
    applied = await turn_on(app, room_id, owner)
    message = f"Profile sync is on: this room's name, avatar and banner now follow {owner}'s Matrix profile."
    message += _left_out(applied, "here")
    await notice(request, room_id, message, html_message=html.escape(message))
