"""``]allow``, ``]disallow`` and ``]allowed``: which users of other
homeservers may use the bridge (see ``bridge.third_party``). As the Nostr
bridge's ``[allow`` and the ActivityPub bridge's ``;allow``, without their
shadow tier and room grants. Bridge admins only.

A grant's tier is ``full`` (the default) or ``matrix-only`` (into the
bridge's rooms only, with no identity and nothing bridged; see
``bridge.third_party``).

A grant to a whole homeserver lets in everyone on a server this one
doesn't control, so it is only made once the admin replies "confirm" to
the warning (``bridge.danger``'s confirmations). The rest only narrows
access, or names one user, and takes effect at once.

A grant may name the domain the granted users' new identities go on
(``domain example.com``, one of the bridge's domains; see
``bridge.domains``). Granting again without one keeps the domain already
named. A ban names none.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from fastapi import Request

from bridge.admins import is_admin
from bridge.commands import notice
from bridge.danger import _warn
from bridge.domains import refresh_grant_domains
from bridge.pending_knocks import accept_pending_knocks_later
from bridge.additional_domains import is_local_server
from bridge.third_party import FULL, GRANT_TIERS, MATRIX_ONLY, local_servers_text

RULE_TYPES = ("mxid", "homeserver")
ALLOW_HOMESERVER_ACTION = "allow_homeserver"

_MXID_RE = re.compile(r"^@[^:\s]+:[A-Za-z0-9.\-]+(?::\d+)?$")
# A server name: a domain, maybe with a port. Just enough to keep obvious
# garbage out of the grants.
_HOMESERVER_RE = re.compile(r"^[A-Za-z0-9.\-]+(?::\d+)?$")


def _allow_usage(p: str) -> str:
    return (f"Usage: {p}allow mxid @user:example.org [full|matrix-only] [domain example.com] | "
            f"{p}allow homeserver example.org [full|matrix-only] [domain example.com]")


def _disallow_usage(p: str) -> str:
    return f"Usage: {p}disallow mxid @user:example.org | {p}disallow homeserver example.org"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse(argument: str, usage: str, domains: list[str] | None = None) -> tuple[str, str, str | None, str] | str:
    """``(rule_type, value, domain, tier)``, or what to say instead. The
    tier is ``full`` unless ``matrix-only`` is given (``]disallow`` and
    revoke ignore it). ``domains`` is the bridge's domains when a ``domain
    <d>`` may follow (``]allow``), else ``None``; ``domain`` is ``None``
    without one."""
    parts = argument.split()
    if len(parts) < 2 or parts[0].lower() not in RULE_TYPES:
        return usage
    rule_type, value, rest = parts[0].lower(), parts[1], parts[2:]
    domain = None
    tier = None
    while rest:
        word = rest.pop(0).lower()
        if word in GRANT_TIERS and tier is None:
            tier = word
        elif word == "domain" and domains is not None and domain is None and rest:
            domain = rest.pop(0).lower().rstrip(".")
            if domain not in domains:
                return f"{domain} isn't one of this bridge's domains ({', '.join(domains)})."
        else:
            return usage
    if rule_type == "mxid":
        if not _MXID_RE.match(value):
            return f"{value} doesn't look like a valid MXID (e.g. @user:example.org)."
        return rule_type, value, domain, tier or FULL
    if not _HOMESERVER_RE.match(value):
        return f"{value} doesn't look like a valid homeserver domain."
    return rule_type, value.lower(), domain, tier or FULL


def _local_homeserver_refusal(config, homeserver: str) -> str | None:
    """What to say to a grant for one of the bridge's own homeserver names
    (``homeserver`` lowercased), whose users never need one."""
    if not is_local_server(config, homeserver):
        return None
    return f"{homeserver} is this bridge's own homeserver: its users are local and need no grant."


def _domain_note(app, mxid: str, domain: str | None, tier: str = FULL) -> str:
    """What to add to an answer about a grant naming ``domain``."""
    if domain is None:
        return ""
    where = app.state.handle_policy.user_domain(mxid)
    if where != domain:
        return f" Their handles stay on {where}, their homeserver's own domain."
    if tier == MATRIX_ONLY:
        return f" They belong to {domain}: its bot invites them where it can."
    return f" Their new identities get handles on {domain}; ones they already have stay where they are."


_MATRIX_ONLY_NOTE = (" Matrix-only: they can join this bridge's rooms, but get no Bluesky identity and nothing "
                     "they do is bridged. Identities they already have stay, parked.")


async def handle_allow(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """Grant a user, or (after a confirm) a homeserver, access."""
    app = request.app
    config = app.state.config
    p = config.appservice.command_prefix
    if not await is_admin(app, sender):
        await notice(request, room_id, "Only a bridge admin can manage third-party access.")
        return
    parsed = _parse(argument, _allow_usage(p), app.state.handle_policy.domains)
    if isinstance(parsed, str):
        await notice(request, room_id, parsed)
        return
    rule_type, value, domain, tier = parsed
    if rule_type == "mxid":
        await app.state.repository.add_third_party_allow(
            "mxid", value, tier, granted_by=sender, now=_now(), domain=domain
        )
        await refresh_grant_domains(app)
        note = "" if config.bridge.third_party_access else " Third-party access is off, so this takes effect once it is on."
        what = f"Allowed {value} into this bridge's rooms.{_MATRIX_ONLY_NOTE}" if tier == MATRIX_ONLY else (
            f"Allowed {value} to use this bridge.")
        await notice(request, room_id, f"{what}{_domain_note(app, value, domain, tier)}{note}")
        accept_pending_knocks_later(request, room_id, "Let in {n} knock(s) of theirs from before the grant.", mxid=value)
        return
    refusal = _local_homeserver_refusal(config, value)
    if refusal is not None:
        await notice(request, room_id, refusal)
        return
    args = {"homeserver": value}
    if domain is not None:
        args["domain"] = domain
    if tier == MATRIX_ONLY:
        args["tier"] = tier
        headline = f"This will let EVERY user on {value} into this bridge's rooms, Matrix-only."
        steps = [
            "That is every account on a server you don't control, not just people you already trust.",
            "Each of them may join the rooms a user with a grant may join (knocks are accepted), but gets no "
            "Bluesky identity and nothing they do is bridged.",
            *([f"They belong to {domain}: its bot invites them where it can."] if domain is not None else []),
            f'It can be undone with "{p}disallow homeserver {value}".',
        ]
    else:
        headline = f"This will let EVERY user on {value} use this bridge."
        steps = [
            "That is every account on a server you don't control, not just people you already trust.",
            "Each of them may create Bluesky identities and use every command a user of this server can.",
            *([f"Their new identities get handles on {domain}."] if domain is not None else []),
            f'It can be undone with "{p}disallow homeserver {value}", but identities already created stay '
            f'until their owners run "{p}delete profile".',
        ]
    await _warn(
        request, room_id, action=ALLOW_HOMESERVER_ACTION, user=sender, args=args, headline=headline, steps=steps,
    )


async def execute_allow_homeserver(request: Request, *, sender: str, room_id: str, args: dict) -> None:
    """A "confirm" to "allow homeserver": a bridge-wide admin action, so
    whoever confirms must (still) be an admin."""
    app = request.app
    homeserver = args.get("homeserver")
    domain = args.get("domain")
    tier = args.get("tier", FULL)
    if not isinstance(homeserver, str) or not _HOMESERVER_RE.match(homeserver) or tier not in GRANT_TIERS:
        return
    if not await is_admin(app, sender):
        await notice(request, room_id, "Only a bridge admin can confirm this.")
        return
    refusal = _local_homeserver_refusal(app.state.config, homeserver)
    if refusal is not None:  # the bridge's names changed since the warning
        await notice(request, room_id, refusal)
        return
    if domain is not None and domain not in app.state.handle_policy.domains:
        # The bridge's domains changed since the warning.
        await notice(request, room_id, f"{domain} is no longer one of this bridge's domains, so nothing was granted.")
        return
    await app.state.repository.add_third_party_allow(
        "homeserver", homeserver, tier, granted_by=sender, now=_now(), domain=domain
    )
    await refresh_grant_domains(app)
    if tier == MATRIX_ONLY:
        where = f" They belong to {domain}: its bot invites them where it can." if domain is not None else ""
        await notice(
            request, room_id, f"Allowed every user on {homeserver} into this bridge's rooms.{_MATRIX_ONLY_NOTE}{where}"
        )
    else:
        where = f" Their new identities get handles on {domain}." if domain is not None else ""
        await notice(request, room_id, f"Allowed every user on {homeserver} to use this bridge.{where}")
    accept_pending_knocks_later(
        request, room_id, "Let in {n} knock(s) from that homeserver from before the grant.", homeserver=homeserver
    )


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
    rule_type, value, _domain, _tier = parsed
    repository = app.state.repository
    if rule_type == "mxid":
        await repository.set_third_party_ban(value, granted_by=sender, now=_now())
        await refresh_grant_domains(app)
        await notice(
            request,
            room_id,
            f"Banned {value} from this bridge. This overrides their homeserver's grant. To lift it, run "
            f'"{p}allow mxid {value}". Identities they already have stay, but nothing they do goes out.',
        )
        return
    await repository.remove_third_party_allow("homeserver", value)
    await refresh_grant_domains(app)
    await notice(
        request,
        room_id,
        f"Removed the homeserver grant for {value}. Identities already created under it stay, but nothing they do "
        f'goes out. "{p}allowed" lists the grants left.',
    )


async def handle_revoke(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """Delete one grant row outright, whatever its tier: a user's grant
    or ban, or a homeserver's grant. The widget's Revoke (and Unban) in
    Admin > Access; unlike ``]disallow`` it never bans anyone. A user
    whose own row goes falls back to their homeserver's grant, if any."""
    app = request.app
    if not await is_admin(app, sender):
        await notice(request, room_id, "Only a bridge admin can manage third-party access.")
        return
    parsed = _parse(argument, "Revoke needs mxid @user:example.org or homeserver example.org.")
    if isinstance(parsed, str):
        await notice(request, room_id, parsed)
        return
    rule_type, value, _domain, _tier = parsed
    repository = app.state.repository
    existing = next(
        (g for g in await repository.list_third_party_allows() if g.rule_type == rule_type and g.value == value), None
    )
    if existing is None:
        await notice(request, room_id, f"There is no grant or ban for {value}.")
        return
    await repository.remove_third_party_allow(rule_type, value)
    await refresh_grant_domains(app)
    if existing.tier == "banned":
        what = f"Lifted the ban on {value}. Their homeserver's grant, if any, applies to them again."
    elif rule_type == "mxid":
        what = f"Removed the grant for {value}. Their homeserver's grant, if any, still applies to them."
    else:
        what = f"Removed the homeserver grant for {value}."
    await notice(request, room_id, f"{what} Identities already created stay.")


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
            f"{local_servers_text(config)} may use the bridge."
        )
        return
    lines = [f"Third-party access is {switch}.", ""]
    for rule_type in RULE_TYPES:
        matching = [grant for grant in grants if grant.rule_type == rule_type]
        if matching:
            lines.append(f"{rule_type}:")
            lines.extend(
                f"- {grant.value}: {grant.tier}{f', domain {grant.domain}' if grant.domain else ''} (by {grant.granted_by})"
                for grant in matching
            )
    await notice(request, room_id, "\n".join(lines))
