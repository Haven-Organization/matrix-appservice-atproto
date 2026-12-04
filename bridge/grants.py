"""``]allow``, ``]disallow`` and ``]allowed``: which users of other
homeservers may use the bridge (see ``bridge.third_party``). As the Nostr
bridge's ``[allow`` and the ActivityPub bridge's ``;allow``, without their
shadow tier and room grants. Bridge admins only.

A grant to a whole homeserver lets in everyone on a server this one
doesn't control, so it is only made once the admin replies "confirm" to
the warning (``bridge.danger``'s confirmations). The rest only narrows
access, or names one user, and takes effect at once.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from fastapi import Request

from bridge.admins import is_admin
from bridge.commands import notice
from bridge.danger import _warn

RULE_TYPES = ("mxid", "homeserver")
ALLOW_HOMESERVER_ACTION = "allow_homeserver"

_MXID_RE = re.compile(r"^@[^:\s]+:[A-Za-z0-9.\-]+(?::\d+)?$")
# A server name: a domain, maybe with a port. Just enough to keep obvious
# garbage out of the grants.
_HOMESERVER_RE = re.compile(r"^[A-Za-z0-9.\-]+(?::\d+)?$")


def _allow_usage(p: str) -> str:
    return f"Usage: {p}allow mxid @user:example.org | {p}allow homeserver example.org"


def _disallow_usage(p: str) -> str:
    return f"Usage: {p}disallow mxid @user:example.org | {p}disallow homeserver example.org"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse(argument: str, usage: str) -> tuple[str, str] | str:
    """``(rule_type, value)``, or what to say instead. A trailing "full"
    (the only tier there is here) is accepted, as the other bridges take
    one."""
    parts = argument.split()
    if len(parts) == 3 and parts[2].lower() == "full":
        parts = parts[:2]
    if len(parts) != 2 or parts[0].lower() not in RULE_TYPES:
        return usage
    rule_type, value = parts[0].lower(), parts[1]
    if rule_type == "mxid":
        if not _MXID_RE.match(value):
            return f"{value} doesn't look like a valid MXID (e.g. @user:example.org)."
        return rule_type, value
    if not _HOMESERVER_RE.match(value):
        return f"{value} doesn't look like a valid homeserver domain."
    return rule_type, value.lower()


async def handle_allow(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """Grant a user, or (after a confirm) a homeserver, access."""
    app = request.app
    config = app.state.config
    p = config.appservice.command_prefix
    if not await is_admin(app, sender):
        await notice(request, room_id, "Only a bridge admin can manage third-party access.")
        return
    parsed = _parse(argument, _allow_usage(p))
    if isinstance(parsed, str):
        await notice(request, room_id, parsed)
        return
    rule_type, value = parsed
    if rule_type == "mxid":
        await app.state.repository.add_third_party_allow("mxid", value, "full", granted_by=sender, now=_now())
        note = "" if config.bridge.third_party_access else " Third-party access is off, so this takes effect once it is on."
        await notice(request, room_id, f"Allowed {value} to use this bridge.{note}")
        return
    await _warn(
        request,
        room_id,
        action=ALLOW_HOMESERVER_ACTION,
        user=sender,
        args={"homeserver": value},
        headline=f"This will let EVERY user on {value} use this bridge.",
        steps=[
            "That is every account on a server you don't control, not just people you already trust.",
            "Each of them may create Bluesky identities and use every command a user of this server can.",
            f'It can be undone with "{p}disallow homeserver {value}", but identities already created stay '
            f'until their owners run "{p}delete profile".',
        ],
    )


async def execute_allow_homeserver(request: Request, *, sender: str, room_id: str, args: dict) -> None:
    """A "confirm" to "allow homeserver": a bridge-wide admin action, so
    whoever confirms must (still) be an admin."""
    homeserver = args.get("homeserver")
    if not isinstance(homeserver, str) or not _HOMESERVER_RE.match(homeserver):
        return
    if not await is_admin(request.app, sender):
        await notice(request, room_id, "Only a bridge admin can confirm this.")
        return
    await request.app.state.repository.add_third_party_allow("homeserver", homeserver, "full", granted_by=sender, now=_now())
    await notice(request, room_id, f"Allowed every user on {homeserver} to use this bridge.")


async def handle_disallow(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """Take a homeserver's grant away, or ban one user (a ban outranks
    their homeserver's grant). Immediate: it can only narrow access. Never
    deletes an identity made under the grant."""
    app = request.app
    p = app.state.config.appservice.command_prefix
    if not await is_admin(app, sender):
        await notice(request, room_id, "Only a bridge admin can manage third-party access.")
        return
    parsed = _parse(argument, _disallow_usage(p))
    if isinstance(parsed, str):
        await notice(request, room_id, parsed)
        return
    rule_type, value = parsed
    repository = app.state.repository
    if rule_type == "mxid":
        await repository.set_third_party_ban(value, granted_by=sender, now=_now())
        await notice(
            request,
            room_id,
            f"Banned {value} from this bridge. This overrides their homeserver's grant. To lift it, run "
            f'"{p}allow mxid {value}". Identities they already have stay, but nothing they do goes out.',
        )
        return
    await repository.remove_third_party_allow("homeserver", value)
    await notice(
        request,
        room_id,
        f"Removed the homeserver grant for {value}. Identities already created under it stay, but nothing they do "
        f'goes out. "{p}allowed" lists the grants left.',
    )


async def handle_allowed(request: Request, *, sender: str, room_id: str) -> None:
    app = request.app
    config = app.state.config
    if not await is_admin(app, sender):
        await notice(request, room_id, "Only a bridge admin can view third-party access grants.")
        return
    grants = await app.state.repository.list_third_party_allows()
    switch = "on" if config.bridge.third_party_access else "off"
    if not grants:
        await notice(
            request, room_id, f"No third-party access grants (bridge.third_party_access is {switch}): only users of "
            f"{config.synapse.server_name} may use the bridge."
        )
        return
    lines = [f"Third-party access is {switch}.", ""]
    for rule_type in RULE_TYPES:
        matching = [grant for grant in grants if grant.rule_type == rule_type]
        if matching:
            lines.append(f"{rule_type}:")
            lines.extend(f"- {grant.value}: {grant.tier} (by {grant.granted_by})" for grant in matching)
    await notice(request, room_id, "\n".join(lines))
