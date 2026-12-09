"""Third-party access: users of other homeservers, as in the Nostr and
ActivityPub bridges.

Users of other homeservers can't use the bridge at all unless
``bridge.third_party_access`` is on and a bridge admin has granted them
access (``]allow``, stored as ``ThirdPartyAllow`` rows): one user
(``mxid``) or everyone on a homeserver (``homeserver``). A ``full`` grant is
everything a local user can do, identities included; ``matrix-only`` is
less (see below). The other bridges also have a ``shadow`` tier and room
grants, for an identity that is made automatically the first time
someone replies or reacts; this bridge never makes an identity nobody
asked for, so neither has a use here.

An ``mxid`` row wins over a ``homeserver`` row, and ``]disallow mxid``
stores a ban, which shuts that one user out whatever their homeserver's
grant says. Everything is checked again at every action, never cached, so
a change takes effect at once. Taking a grant away never deletes
anything: the identities stay, parked (nothing they do goes out), until
access is granted again or their owner deletes them.

Users of an additional domain's ``matrix_server_name`` that is another
name of the bridge's own homeserver (its ``same_homeserver``, see
``bridge.additional_domains``) are local users like the primary server's.
Those of one that isn't are users of another homeserver like any other
here: they need a grant too, and their handles are then on that domain.

A grant has one of two tiers. ``full`` is the above. ``matrix-only``
(``MATRIX_ONLY``) only lets the user into the bridge's rooms as a granted
user would be let in (knocks accepted, a domain bot's invite): they never
get an identity or a handle, may give no command but ``help`` (and
``delete profile`` while an identity from an earlier grant is left), use
the widget read-only, get no welcome or notifications room, and nothing
they do is bridged, not even as an allowed poster (``bridge.posters``). A
user moved to it from ``full`` keeps their identities, parked as above;
redacting a post that went out earlier still deletes it (``bridge.profile_posts``).
The tier is an mxid or homeserver grant's like any other, so the same
precedence decides it: a user's own row (a ban included) over their
homeserver's. From most to least access: local user, ``full``,
``matrix-only``, no grant, banned.
"""

from __future__ import annotations

from fastapi import FastAPI

from bridge.additional_domains import is_local_server, local_server_names


def homeserver_of(mxid: str) -> str:
    """``@user:example.org`` -> ``example.org`` (``""`` without a colon)."""
    return mxid.split(":", 1)[1].lower() if ":" in mxid else ""


def is_local_user(config, mxid: str) -> bool:
    """A user of the bridge's own homeserver, under any of its names."""
    return is_local_server(config, homeserver_of(mxid))


def is_third_party(config, mxid: str) -> bool:
    """A user of another homeserver."""
    return not is_local_user(config, mxid)


def local_servers_text(config) -> str:
    """The local server names for a message, the primary first:
    ``example.org`` or ``example.org and example.com``."""
    primary = config.synapse.server_name.lower()
    others = sorted(local_server_names(primary, getattr(getattr(config, "bridge", None), "additional_domains", ())) - {primary})
    names = [primary, *others]
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


FULL = "full"
MATRIX_ONLY = "matrix-only"
# What a grant may be (a ban is an mxid row's "banned", see ``bridge.grants``).
GRANT_TIERS = (FULL, MATRIX_ONLY)

MATRIX_ONLY_REFUSAL = "Your access to this bridge is Matrix-only: you can join its rooms, but nothing you do is bridged."


async def resolve_third_party_tier(app: FastAPI, mxid: str) -> str | None:
    """``full``, ``matrix-only`` or ``None`` for a third party right now,
    by their grants alone (whether third-party access is on is not looked
    at)."""
    return await app.state.repository.resolve_third_party_tier(mxid=mxid, homeserver=homeserver_of(mxid))


async def may_use_bridge(app: FastAPI, mxid: str) -> bool:
    """A local user, or a third party with access on and a ``full`` grant:
    who may have identities, give commands and use the widget's actions."""
    from bridge.commands import is_bridge_user  # bridge.commands imports this module

    config = app.state.config
    if not mxid.startswith("@") or ":" not in mxid or is_bridge_user(config, mxid):
        return False
    if not is_third_party(config, mxid):
        return True
    return await _granted_tier(app, mxid) == FULL


async def _granted_tier(app: FastAPI, mxid: str) -> str | None:
    """A third party's tier while third-party access is on, else ``None``."""
    if not app.state.config.bridge.third_party_access:
        return None
    return await resolve_third_party_tier(app, mxid)


async def is_matrix_only(app: FastAPI, mxid: str) -> bool:
    """A third party whose access is ``matrix-only`` right now: let into
    rooms, but nothing they do is bridged and they get no identity."""
    config = app.state.config
    if not mxid.startswith("@") or ":" not in mxid or not is_third_party(config, mxid):
        return False
    return await _granted_tier(app, mxid) == MATRIX_ONLY


async def may_enter_rooms(app: FastAPI, mxid: str) -> bool:
    """Who the bridge lets into its rooms as one of its users (knocks,
    a domain bot's invite): whoever ``may_use_bridge``, and a third party
    whose access is ``matrix-only``."""
    return await may_use_bridge(app, mxid) or await is_matrix_only(app, mxid)
