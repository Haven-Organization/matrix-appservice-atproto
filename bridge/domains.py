"""Which domain a Bluesky handle is on (``bridge.domain`` or one of
``bridge.additional_domains``), and whose handles may be which.

A handle is ``<label>.<domain>``. A label on the primary domain is stored
bare (``alice``), as it always was, and one on an additional domain with
its domain (``alice@example.com``), so ``alice`` and ``alice@example.com``
are two different handles. Everything that turns a stored label into a
handle, or a request's ``Host`` into a stored label, goes through
``HandleDomains``, which has the same interface as one ``HandlePolicy``.

Whose handles are on which domain: a Matrix user's homeserver decides.
Users of an additional domain's ``matrix_server_name`` get their handles
there, everyone else on the primary domain. Users of other homeservers
(let in by a grant, see ``bridge.third_party``) are on the primary domain
under labels ending in ``--<their homeserver>`` (``alice--matrix-org``). No
other label may contain ``--``, so theirs can never be a local user's.

A grant may name a domain (``]allow ... domain example.com``): the
granted users' new handles then go there instead. The user's own grant
names it first, else their homeserver's. Their labels keep the ``--``
form there too (``alice--matrix-org@example.com``): a plain label on any
domain is only ever that domain's own users'. Users of an additional
domain's own homeserver stay on it whatever a grant says, and nothing
moves an identity that already exists. The grants' domains are kept here
in memory (``set_grants``), as these methods can't wait on the database:
``refresh_grant_domains`` reloads them at startup and after every change.
"""

from __future__ import annotations

from typing import Any, Iterable
from urllib.parse import urlsplit

from starlette.types import ASGIApp, Receive, Scope, Send

from bridge.additional_domains import AdditionalDomain, _host as request_host
from bridge.atproto.handle_probe import PROBE_PATH_PREFIX
from bridge.atproto.handles import HandlePolicy, Rejection, RejectionKind, infrastructure_labels, label_for_localpart

THIRD_PARTY_SEPARATOR = "--"
# The stored label of the domain itself as a handle (``example.org``, not
# ``alice.example.org``), see ``HandleDomains.is_domain_label``. Never a
# label otherwise: labels are a-z, 0-9 and hyphens.
DOMAIN_LABEL = "_"


class HandleDomains:
    """The handle rules of every domain this bridge names handles under."""

    def __init__(
        self, primary: HandlePolicy, *, server_name: str, additional: Iterable[tuple[AdditionalDomain, HandlePolicy]] = ()
    ) -> None:
        self.primary = primary
        self.domain = primary.domain
        self.server_name = server_name.lower()
        self._additional = {entry.domain: (entry, policy) for entry, policy in additional}
        # (rule_type, value) -> the domain a grant (not a ban) names.
        self._grant_domains: dict[tuple[str, str], str] = {}

    @property
    def domains(self) -> list[str]:
        """Every domain handles are named under, the primary first."""
        return [self.domain, *self._additional]

    def base_url_for(self, label: str) -> str | None:
        """The PDS address of the additional domain ``label`` is on, or
        ``None`` for a label on the primary domain (or on a domain no
        longer configured): those are hosted at ``bridge.public_base_url``."""
        found = self._additional.get(self.split(label)[1])
        return found[0].public_base_url if found is not None else None

    def base_url_for_user(self, mxid: str) -> str | None:
        """The address of ``mxid``'s domain (``user_domain``) if it is an
        additional one, else ``None`` (the primary's, ``bridge.public_base_url``)."""
        found = self._additional.get(self.user_domain(mxid))
        return found[0].public_base_url if found is not None else None

    @property
    def additional_base_urls(self) -> list[str]:
        """Every additional domain's PDS address."""
        return [entry.public_base_url for entry, _policy in self._additional.values()]

    # -- stored labels -----------------------------------------------------------

    def split(self, label: str) -> tuple[str, str]:
        """A stored label as ``(label, domain)``."""
        local, at, domain = label.partition("@")
        return (local, domain) if at else (label, self.domain)

    def stored(self, local: str, domain: str) -> str:
        return local if domain == self.domain else f"{local}@{domain}"

    def policy_for(self, label: str) -> HandlePolicy | None:
        domain = self.split(label)[1]
        if domain == self.domain:
            return self.primary
        found = self._additional.get(domain)
        return found[1] if found is not None else None

    # -- the HandlePolicy interface --------------------------------------------------

    def is_domain_label(self, label: str) -> bool:
        """Whether ``label`` is a domain itself as a handle. Who may hold
        one is ``bridge.handle_provisioning.domain_handle_problem``'s to say."""
        return self.split(label)[0] == DOMAIN_LABEL

    def handle_for_label(self, label: str) -> str:
        local, domain = self.split(label)
        return domain if local == DOMAIN_LABEL else f"{local}.{domain}"

    def label_for_host(self, host: str) -> str | None:
        """The stored label a request's ``Host`` header names, or ``None``.
        The most specific domain wins, should one domain be under another."""
        bare = host.lower().split(":", 1)[0].rstrip(".")
        if bare in self.domains:
            return self.stored(DOMAIN_LABEL, bare)
        for domain in sorted(self._additional, key=len, reverse=True):
            local = self._additional[domain][1].label_for_host(host)
            if local is not None:
                return self.stored(local, domain)
        return self.primary.label_for_host(host)

    def check(self, label: str, owner: str | None = None) -> Rejection | None:
        """``owner``: who wants it; their own Matrix name may be on the
        built-in reserved list (see ``HandlePolicy.check``)."""
        policy = self.policy_for(label)
        if policy is None:
            return Rejection(RejectionKind.INVALID, f"'{label}' isn't on a domain of this bridge.")
        if self.is_domain_label(label):
            return None
        own = owner is not None and self.matrix_user_for_label(label) == owner
        return policy.check(self.split(label)[0], own=own)

    # -- whose labels -------------------------------------------------------------------

    def set_grants(self, grants: Iterable[Any]) -> None:
        """Remember the domains ``grants`` (``ThirdPartyAllow`` rows) name."""
        self._grant_domains = {
            (grant.rule_type, grant.value): grant.domain for grant in grants if grant.tier != "banned" and grant.domain
        }

    def _home_domain(self, server: str) -> str | None:
        """The domain of the homeserver ``server`` itself, if it has one."""
        if server == self.server_name:
            return self.domain
        return next((d for d, (entry, _p) in self._additional.items() if entry.matrix_server_name == server), None)

    def matrix_user_for_label(self, label: str) -> str | None:
        """The Matrix user whose name ``label`` is (``alice`` ->
        ``@alice:<primary server name>``, ``alice@example.com`` -> ``@alice:``
        that domain's ``matrix_server_name``), or ``None`` for a label on a
        domain no longer configured. Someone else's Matrix name is theirs
        here too, as in the other bridges (see ``bridge.handle_provisioning``)."""
        local, domain = self.split(label)
        if local == DOMAIN_LABEL:
            return None
        if domain == self.domain:
            return f"@{local}:{self.server_name}"
        found = self._additional.get(domain)
        return f"@{local}:{found[0].matrix_server_name}" if found is not None else None

    def user_domain(self, mxid: str) -> str:
        """The domain ``mxid``'s new handles are on: their homeserver's own,
        else the one their grant names (theirs first, then their
        homeserver's), else the primary."""
        server = mxid.partition(":")[2].lower()
        home = self._home_domain(server)
        if home is not None:
            return home
        for key in (("mxid", mxid), ("homeserver", server)):
            named = self._grant_domains.get(key)
            if named == self.domain or named in self._additional:
                return named
        return self.domain

    def _third_party_suffix(self, mxid: str) -> str | None:
        """``--<homeserver>`` for a user whose handles need one: a user of
        another homeserver, with no additional domain of their own. On any
        domain, the one a grant chose included, so such a handle can never
        be the name of that domain's own users."""
        server = mxid.partition(":")[2].lower()
        if self._home_domain(server) is not None:
            return None
        return THIRD_PARTY_SEPARATOR + label_for_localpart(server)

    def default_label(self, mxid: str) -> str:
        """What a bare "create profile" gives ``mxid``: their localpart, on
        their domain, with their homeserver after it if they need one."""
        local = label_for_localpart(mxid.removeprefix("@").partition(":")[0])
        suffix = self._third_party_suffix(mxid)
        return self.stored(local + (suffix or ""), self.user_domain(mxid))

    def requested_label(self, mxid: str, text: str) -> str | None:
        """What ``mxid`` typed as a handle of theirs (``work``, ``Work``,
        ``work.<their domain>``), as a stored label. ``None`` if it names
        another domain."""
        domain = self.user_domain(mxid)
        name = text.strip().lower().removeprefix("@").rstrip(".")
        if name == domain:
            return self.stored(DOMAIN_LABEL, domain)
        if name.endswith(f".{domain}"):
            name = name[: -len(domain) - 1]
        elif "@" in name:
            name, _, at_domain = name.partition("@")
            if at_domain != domain:
                return None
        if "." in name:
            return None
        suffix = self._third_party_suffix(mxid)
        if suffix is not None and not name.endswith(suffix):
            name += suffix
        return self.stored(name, domain)

    def namespace_problem(self, mxid: str, label: str) -> Rejection | None:
        """Why ``label`` can't be ``mxid``'s, by whose it is (the domain,
        and the ``--`` part), rather than by the reserved-name rules."""
        local, domain = self.split(label)
        if domain != self.user_domain(mxid):
            return Rejection(RejectionKind.INVALID, f"Your handles are on {self.user_domain(mxid)}.")
        if local == DOMAIN_LABEL:
            return None
        suffix = self._third_party_suffix(mxid)
        if suffix is None:
            if THIRD_PARTY_SEPARATOR in local:
                return Rejection(RejectionKind.INVALID, f"'{local}' can't have two hyphens in a row.")
            return None
        name = local[: -len(suffix)] if local.endswith(suffix) else ""
        if not name or THIRD_PARTY_SEPARATOR in name:
            return Rejection(
                RejectionKind.INVALID, f"Handles of users of your homeserver end in '{suffix}', with no other '--' before it."
            )
        return None


async def refresh_grant_domains(app: Any) -> None:
    """Reload the grants' domains into ``app.state.handle_policy``."""
    app.state.handle_policy.set_grants(await app.state.repository.list_third_party_allows())


def build_handle_domains(config: Any) -> HandleDomains:
    """The handle rules for ``config``: the same reserved and allowed lists
    on every domain, and each domain keeps the labels the bridge's own
    addresses (and the other domains, if under it) occupy."""
    entries = tuple(getattr(config.bridge, "additional_domains", ()) or ())
    urls = [config.bridge.public_base_url, *(e.public_base_url for e in entries)]
    names = [f"https://{d}" for d in (config.bridge.domain, *(e.domain for e in entries))]

    def policy(domain: str) -> HandlePolicy:
        return HandlePolicy(
            domain,
            reserved=config.handles.reserved,
            allowed=config.handles.allowed,
            infrastructure=infrastructure_labels(domain, *urls, *names),
        )

    return HandleDomains(
        policy(config.bridge.domain),
        server_name=config.synapse.server_name,
        additional=[(entry, policy(entry.domain)) for entry in entries],
    )


# -- what an additional domain's handle hostnames serve -------------------------------------

_LABEL_HOST_PATHS = ("/.well-known/atproto-did",)


def _label_host_path(path: str) -> bool:
    return path in _LABEL_HOST_PATHS or path.startswith(PROBE_PATH_PREFIX)


def _additional_label_host(config: Any, host: str) -> bool:
    """Whether ``host`` is an additional domain or a name under one, and
    not one of the bridge's own addresses."""
    bridge = config.bridge
    entries = tuple(getattr(bridge, "additional_domains", ()) or ())
    if not entries or not host:
        return False
    own_hosts = {urlsplit(bridge.public_base_url).hostname or "", *(e.host for e in entries)}
    if host in own_hosts:
        return False
    owner = max(
        (d for d in (bridge.domain, *(e.domain for e in entries)) if host == d or host.endswith(f".{d}")),
        key=len,
        default=None,
    )
    return owner is not None and owner != bridge.domain


class AdditionalLabelHosts:
    """Handle hostnames on an additional domain (``alice.example.com``)
    answer handle resolution and the routing probe, and nothing else: the
    rest of this bridge belongs to the primary domain, and must not be
    reachable under another domain's names. The additional domain's own
    address is ``bridge.additional_domains.AdditionalDomainHosts``'s."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            config = getattr(getattr(scope.get("app"), "state", None), "config", None)
            if (
                config is not None
                and _additional_label_host(config, request_host(scope))
                and not (scope["type"] == "http" and _label_host_path(str(scope.get("path", ""))))
            ):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                await send({"type": "http.response.start", "status": 404,
                            "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
                await send({"type": "http.response.body", "body": b"Not found"})
                return
        await self._app(scope, receive, send)
