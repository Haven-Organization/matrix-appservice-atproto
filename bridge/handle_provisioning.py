"""Claiming an ATProto handle for a Matrix user.

The one entry point every path that gives a Matrix user an ATProto identity
must go through, so the reserved-name rules can't be bypassed by whichever
feature happens to create the account. Order of checks, cheapest first:

1. The label is in the user's namespace: on their domain, and with their
   homeserver after it if they are of another homeserver (see
   ``bridge.domains``). Whether they may use the bridge at all (a local
   user, or a grant) is decided before this, by ``bridge.third_party``.
2. ``HandlePolicy.check``: syntax, and the reserved lists.
3. Nobody else holds the label.
4. The label isn't another Matrix user's name on that domain's homeserver
   (``alice.example.org`` while ``@alice:example.org`` exists, for anyone
   but that user), as the ActivityPub and Nostr bridges reserve them.
5. ``HandleRoutingProber``: the hostname really reaches this bridge, i.e.
   no other service on the site already answers for that subdomain.
6. The atomic claim itself (which re-decides 3 under a race).
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from bridge.atproto.handle_probe import HandleRoutingProber, ProbeResult
from bridge.atproto.handles import Rejection, RejectionKind
from bridge.repository import BridgeRepository, HandleClaim
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

# Whether a Matrix user exists (see ``matrix_user_exists``).
UserExists = Callable[[str], Awaitable[bool]]


def matrix_user_exists(synapse: Any) -> UserExists:
    """A ``UserExists`` asking the homeserver for the user's profile: a
    clear "not found" means no. A homeserver that won't say (a 403 for
    hidden profiles, say) doesn't block the name, as in the Nostr bridge."""

    async def exists(mxid: str) -> bool:
        try:
            await synapse.get_profile(mxid)
        except SynapseError as exc:
            if exc.status_code != 404:
                logger.info("Couldn't tell whether %s exists (%s); allowing the name", mxid, exc)
            return False
        return True

    return exists


async def matrix_name_problem(policy, user_exists: UserExists | None, *, matrix_user_id: str, label: str) -> Rejection | None:
    """Why ``label`` can't be ``matrix_user_id``'s because it is another
    Matrix user's name on its domain's homeserver (check 4 above)."""
    owner = policy.matrix_user_for_label(label)
    if user_exists is None or owner is None or owner == matrix_user_id:
        return None
    if await user_exists(owner):
        return Rejection(RejectionKind.TAKEN, f"'{policy.handle_for_label(label)}' is reserved for {owner}.")
    return None


class HandleRejected(Exception):
    """The user can't be given a handle; ``rejection.message`` is safe to
    show them."""

    def __init__(self, rejection: Rejection) -> None:
        super().__init__(rejection.message)
        self.rejection = rejection


async def claim_handle_for_user(
    repository: BridgeRepository,
    policy,
    prober: HandleRoutingProber | None,
    *,
    matrix_user_id: str,
    label: str | None = None,
    user_exists: UserExists | None = None,
) -> HandleClaim:
    """Return ``matrix_user_id``'s claim on ``label`` (a stored label, see
    ``bridge.domains``; by default the one a bare "create profile" gives
    them), creating it if needed.

    Idempotent: a user who already holds the label gets that claim back
    unchanged, even if the label has since become reserved (see
    ``audit_handle_claims`` for how that gets surfaced instead).

    ``policy`` is a ``bridge.domains.HandleDomains``. ``prober`` is
    ``None`` when ``handles.verify_routing`` is off. ``user_exists``
    (``None``: no check) tells whether another Matrix user has the name.
    """
    if not matrix_user_id.startswith("@") or ":" not in matrix_user_id:
        raise HandleRejected(Rejection(RejectionKind.INVALID, f"{matrix_user_id} is not a Matrix user."))
    if label is None:
        label = policy.default_label(matrix_user_id)

    existing = await repository.get_handle_claim(label)
    if existing is not None and existing.matrix_user_id == matrix_user_id:
        return existing

    rejection = policy.namespace_problem(matrix_user_id, label) or policy.check(label, matrix_user_id)
    if rejection is not None:
        raise HandleRejected(rejection)

    taken = Rejection(RejectionKind.TAKEN, f"'{policy.handle_for_label(label)}' is already another user's handle.")
    if existing is not None:
        raise HandleRejected(taken)

    rejection = await matrix_name_problem(policy, user_exists, matrix_user_id=matrix_user_id, label=label)
    if rejection is not None:
        raise HandleRejected(rejection)

    if prober is not None:
        result = await prober.probe_host(policy.handle_for_label(label))
        if result is ProbeResult.FOREIGN:
            raise HandleRejected(
                Rejection(
                    RejectionKind.NOT_ROUTED,
                    f"'{policy.handle_for_label(label)}' is already in use by another service on this server.",
                )
            )
        if result is ProbeResult.UNREACHABLE:
            # An operator problem (wildcard DNS/TLS), not the user's --
            # but still fail closed: a handle that can't be fetched fails
            # ATProto verification and shows up as "handle.invalid".
            logger.warning(
                "Refusing handle %s: the hostname is unreachable. Check the wildcard DNS record "
                "and certificate for *.%s.",
                policy.handle_for_label(label),
                policy.split(label)[1],
            )
            raise HandleRejected(
                Rejection(
                    RejectionKind.NOT_ROUTED,
                    f"'{policy.handle_for_label(label)}' can't be reached right now. Ask the server admin.",
                )
            )

    claim = await repository.claim_handle(label, matrix_user_id)
    if claim is None:
        raise HandleRejected(taken)
    logger.info("%s claimed handle %s", matrix_user_id, policy.handle_for_label(label))
    return claim


async def audit_handle_claims(repository: BridgeRepository, policy) -> list[tuple[HandleClaim, Rejection]]:
    """Existing claims the current policy would no longer grant -- e.g. the
    operator added a subdomain to ``handles.reserved`` after a user already
    held it. Nothing is revoked here; taking a live identity's handle away
    is the operator's call, this only finds them."""
    conflicts = []
    for claim in await repository.list_handle_claims():
        rejection = policy.check(claim.label, claim.matrix_user_id)
        if rejection is not None:
            conflicts.append((claim, rejection))
    return conflicts
