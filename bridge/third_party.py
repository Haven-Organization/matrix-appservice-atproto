"""Third-party access: users of other homeservers, as in the Nostr and
ActivityPub bridges.

Users of other homeservers can't use the bridge at all unless
``bridge.third_party_access`` is on and a bridge admin has granted them
access (``]allow``, stored as ``ThirdPartyAllow`` rows): one user
(``mxid``) or everyone on a homeserver (``homeserver``). A grant here is
always ``full``: everything a local user can do, identities included.
The other bridges also have a ``shadow`` tier and room grants, for an
identity that is made automatically the first time someone replies or
reacts; this bridge never makes an identity nobody asked for, so neither
has a use here.

An ``mxid`` row wins over a ``homeserver`` row, and ``]disallow mxid``
stores a ban, which shuts that one user out whatever their homeserver's
grant says. Everything is checked again at every action, never cached, so
a change takes effect at once. Taking a grant away never deletes
anything: the identities stay, parked (nothing they do goes out), until
access is granted again or their owner deletes them.

Users of a homeserver an additional domain is for (``bridge.domains``)
are users of another homeserver like any other here: they need a grant
too, and their handles are then on that domain.
"""

from __future__ import annotations

from fastapi import FastAPI


def homeserver_of(mxid: str) -> str:
    """``@user:example.org`` -> ``example.org`` (``""`` without a colon)."""
    return mxid.split(":", 1)[1].lower() if ":" in mxid else ""


def is_third_party(config, mxid: str) -> bool:
    """A user of another homeserver."""
    return homeserver_of(mxid) != config.synapse.server_name.lower()


async def resolve_third_party_tier(app: FastAPI, mxid: str) -> str | None:
    """``full`` or ``None`` for a third party right now, by their grants
    alone (whether third-party access is on is not looked at)."""
    return await app.state.repository.resolve_third_party_tier(mxid=mxid, homeserver=homeserver_of(mxid))


async def may_use_bridge(app: FastAPI, mxid: str) -> bool:
    """A local user, or a third party with access on and a grant: who may
    have identities, give commands and use the widget's actions."""
    from bridge.commands import is_bridge_user  # bridge.commands imports this module

    config = app.state.config
    if not mxid.startswith("@") or ":" not in mxid or is_bridge_user(config, mxid):
        return False
    if not is_third_party(config, mxid):
        return True
    return config.bridge.third_party_access and await resolve_third_party_tier(app, mxid) == "full"
