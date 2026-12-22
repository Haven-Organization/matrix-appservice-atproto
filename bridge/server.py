"""FastAPI application factory.

Wires together config, the durable ``BridgeRepository`` (sqlite-backed),
the shared ``httpx.AsyncClient``, the handle policy/routing prober, and the
Synapse client, and the PDS (``bridge.pds.Pds``) with its firehose -- then
mounts the handle resolution routes (``bridge.atproto.routes``), the PDS's
XRPC API (``bridge.atproto.xrpc``) and the AppService transaction receiver
(``bridge.appservice_routes``).
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator

import httpx
from fastapi import FastAPI
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from bridge.atproto.handle_probe import HandleRoutingProber, ProbeResult
from bridge.admin_routes import router as admin_router
from bridge.appservice_routes import router as appservice_router
from bridge.atproto.firehose import Firehose
from bridge.atproto.routes import router as atproto_router
from bridge.atproto.xrpc import is_pds_path, pds_error_handler, router as xrpc_router
from bridge.bridge_settings import effective_config
from bridge.config import BridgeConfig
from bridge.commands import bot_mxid
from bridge.backstage_space import join_domain_bots_to_backstage_space
from bridge.domain_bots import domain_bots, load as load_domain_bots
from bridge.global_profile_sync import profile_sync_loop
from bridge.handle_provisioning import audit_handle_claims, domain_handle_problem, matrix_user_exists
from bridge.bridge_info import refresh_all_bridge_info
from bridge.chat import chat_loop, ensure_all_declarations
from bridge.jetstream import JetstreamFeed, catch_up_loop
from bridge.matrix_records import register_matrix_sources
from bridge.notification_poller import notification_loop
from bridge.pds import RELAY_RECHECK_DELAY, Pds, PdsError
from bridge.record_sources import RecordSources
from bridge.follows import unfollow_departed
from bridge.remote_accounts import apply_room_settings
from bridge.room_widget import add_missing_widgets
from bridge.widget import router as widget_router
from bridge.additional_domains import AdditionalDomainHosts, _widget_path
from bridge.domains import AdditionalLabelHosts, HandleDomains, build_handle_domains, refresh_grant_domains
from bridge.widget_ui import WidgetCors
from bridge.widget_browse import router as widget_browse_router
from bridge.widget_actions import router as widget_actions_router
from bridge.repository import BridgeRepository
from bridge.safe_network import public_client
from bridge.storage import open_repository
from bridge.synapse_client import SynapseClient, SynapseError

logger = logging.getLogger(__name__)

# The self-check below goes out over the public path and back in to this
# same process, so it can only succeed once uvicorn is actually accepting
# connections -- which is after lifespan startup returns.
_WILDCARD_SELF_CHECK_DELAY = 3.0


# systemd ordering only guarantees Synapse's process has started, not that
# it is accepting connections yet (a cold start can take a while), so wait
# for it rather than crash on the first request.
_SYNAPSE_READY_TIMEOUT = 60.0
_SYNAPSE_READY_POLL_INTERVAL = 2.0


async def _wait_for_synapse_ready(synapse: SynapseClient, base_url: str) -> None:
    deadline = time.monotonic() + _SYNAPSE_READY_TIMEOUT
    last_exc: Exception | None = None
    logged_wait = False
    while time.monotonic() < deadline:
        try:
            await synapse.get_versions()
            return
        except (httpx.HTTPError, SynapseError) as exc:
            last_exc = exc
            if not logged_wait:
                logger.info("Waiting for Synapse to become reachable at %s...", base_url)
                logged_wait = True
            await asyncio.sleep(_SYNAPSE_READY_POLL_INTERVAL)
    raise RuntimeError(f"Synapse never became reachable at {base_url} after {_SYNAPSE_READY_TIMEOUT:.0f}s") from last_exc


async def _ensure_bot_user(synapse: SynapseClient, config: BridgeConfig) -> None:
    """Register the bot's Matrix account, and each additional domain bot's
    with its own registration (a no-op once they exist), and apply their
    configured profile."""
    localpart = config.appservice.bot_localpart
    registered = []
    for server_name in (None, *(entry.matrix_server_name for entry in domain_bots(config).values())):
        try:
            if server_name:
                await synapse.register_appservice_user(localpart, server_name=server_name)
            else:
                await synapse.register_appservice_user(localpart)
        except SynapseError as exc:
            if exc.errcode != "M_USER_IN_USE":
                # Most likely the registration file isn't loaded by Synapse yet.
                logger.error(
                    "Could not register the bot user @%s:%s: %s. Is the AppService registration listed in "
                    "homeserver.yaml's app_service_config_files, and has Synapse been restarted since?",
                    localpart,
                    server_name or config.synapse.server_name,
                    exc,
                )
                continue
        registered.append(f"@{localpart}:{server_name or config.synapse.server_name}")
    await sync_bot_profile(synapse, config, only=registered)


async def sync_bot_profile(synapse: SynapseClient, config: BridgeConfig, *, only: list[str] | None = None) -> None:
    """Apply the configured bot name and avatar to the bot and each
    additional domain bot (or just those in ``only``), only where they
    differ: every profile write makes Synapse rewrite the bot's membership
    in each of its rooms. Also run when either setting changes (see
    ``bridge.bridge_settings``)."""
    for mxid in (bot_mxid(config), *domain_bots(config)):
        if only is not None and mxid not in only:
            continue
        try:
            profile = await synapse.get_profile(mxid)
        except SynapseError:
            profile = {}
        try:
            name, avatar = config.appservice.bot_display_name, config.appservice.bot_avatar_mxc
            if name and profile.get("displayname") != name:
                await synapse.set_display_name(mxid, name)
            if avatar and profile.get("avatar_url") != avatar:
                await synapse.set_avatar_url(mxid, avatar)
        except SynapseError:
            logger.warning("Could not update the profile of %s", mxid, exc_info=True)


class PublicCors:
    """Lets web pages on any site read the PDS's public endpoints, as
    every other PDS does. Tools that run in the browser -- repository
    explorers, handle checkers -- fetch ``/xrpc/...`` and
    ``/.well-known/...`` straight from the visitor's browser, which
    refuses to show them an answer that doesn't carry this permission, so
    without it they report the server as unreachable. Files linked from
    posts (``/media/...``) need it too: their CSP sandbox gives a video
    opened directly an opaque origin, so the browser's own player fetches
    the file cross-origin and is refused without it. Nothing here relies
    on cookies, so allowing every origin gives nothing away. The Matrix
    and admin routes are left alone: no browser has business there."""

    _PUBLIC_PREFIXES = ("/xrpc/", "/.well-known/", "/media/")

    def __init__(self, app: ASGIApp) -> None:
        self._app = app
        self._cors = CORSMiddleware(app, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"], max_age=86400)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        public = scope["type"] == "http" and str(scope.get("path", "")).startswith(self._PUBLIC_PREFIXES)
        await (self._cors if public else self._app)(scope, receive, send)


def build_handle_policy(config: BridgeConfig) -> HandleDomains:
    """The handle rules of every domain (see ``bridge.domains``)."""
    return build_handle_domains(config)


def build_handle_prober(http_client: httpx.AsyncClient, config: BridgeConfig) -> HandleRoutingProber | None:
    return HandleRoutingProber(http_client, config.bridge.domain) if config.handles.verify_routing else None


def additional_domain_path(path: str) -> bool:
    """What an additional domain's own address serves: the widget, and the
    PDS of the accounts on that domain (see ``bridge.atproto.xrpc``)."""
    return _widget_path(path) or is_pds_path(path)


async def _announce_to_relays(pds: Pds, repository: BridgeRepository) -> None:
    """Once the server is accepting connections, tell the relays this PDS
    is (back) up so they resubscribe -- pointless before any account exists.
    Each address hosting accounts is announced (see ``Pds.request_crawl``).
    Once they have had time to, announce again any account a relay has
    never heard of (see ``Pds.reannounce_unknown_accounts``)."""
    await asyncio.sleep(_WILDCARD_SELF_CHECK_DELAY)
    if any(account.plc_registered for account in await repository.list_accounts()):
        pds.nudge_relays()
        await asyncio.sleep(RELAY_RECHECK_DELAY)
        try:
            await pds.reannounce_unknown_accounts()
        except Exception:
            logger.exception("Checking which accounts the relays know failed")


async def _startup_room_passes(app: FastAPI) -> None:
    """Bring existing rooms into line, one pass after another: the
    additional domains' bots into the backstage space, the rooms' settings,
    who still follows from them, and the widget."""
    for room_pass in (join_domain_bots_to_backstage_space, apply_room_settings, unfollow_departed, add_missing_widgets):
        try:
            await room_pass(app)
        except Exception:
            logger.exception("Startup pass %s failed", room_pass.__name__)


async def _wildcard_self_check(prober: HandleRoutingProber, domains: list[str]) -> None:
    """Tell the operator at startup whether ``*.<domain>`` is set up for
    each domain handles are named under, rather than leaving them to find
    out when the first user is refused a handle."""
    await asyncio.sleep(_WILDCARD_SELF_CHECK_DELAY)
    for domain in domains:
        label = f"probe-{secrets.token_hex(6)}"
        result = await prober.probe_host(f"{label}.{domain}")
        if result is ProbeResult.ROUTED:
            logger.info("Wildcard handle routing for *.%s reaches this bridge", domain)
        else:
            logger.warning(
                "Wildcard handle routing check failed (%s.%s: %s). No handle can be granted until a "
                "*.%s DNS record and TLS certificate route to this bridge with the Host header intact "
                "-- see deploy/nginx.conf.example.",
                label,
                domain,
                result.value,
                domain,
            )


async def _start_e2ee(app: FastAPI, config: BridgeConfig):
    """The bot's encryption (``bridge.e2ee``) when ``bridge.encryption`` is
    on, else None. Imported only then, so mautrix is never loaded without
    it. If it can't start, the bridge runs on without it."""
    settings = config.bridge.encryption
    if not settings.enabled:
        return None
    from bridge.appservice_routes import dispatch_late_decrypted
    from bridge.e2ee import E2EE

    e2ee = None
    try:
        e2ee = E2EE(
            homeserver_url=config.synapse.base_url,
            as_token=config.appservice.as_token,
            bot_mxid=bot_mxid(config),
            server_name=config.synapse.server_name,
            database_dsn=config.storage.postgres.url_dsn(),
            pickle_key=settings.pickle_key or "",
            device_display_name=settings.device_display_name or app.state.config.appservice.bot_display_name,
            ghost_user_prefix=f"@{config.appservice.user_prefix}",
        )
        await e2ee.start()
    except Exception:
        logger.error("Bot encryption could not start; running without it", exc_info=True)
        if e2ee is not None:
            try:
                await e2ee.stop()
            except Exception:
                pass
        return None
    e2ee.on_late_decrypt = lambda event: dispatch_late_decrypted(app, event)
    app.state.synapse.e2ee = e2ee
    return e2ee


def create_app(
    config: BridgeConfig, *, repository: BridgeRepository | None = None, synapse: SynapseClient | None = None
) -> FastAPI:
    """Build the FastAPI app.

    ``repository`` defaults to the one ``storage.backend`` selects (see
    ``bridge.storage.open_repository``): by default a
    ``SqliteBridgeRepository`` at ``{storage.data_dir}/bridge.db``. Pass an alternative implementation
    (e.g. ``SqliteBridgeRepository(":memory:")``) for tests, and likewise a
    ``synapse`` client pointed at a stand-in homeserver.
    """
    owns_repository = repository is None

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # What config.yaml says, never changed; app.state.config is that
        # with the settings changed from the widget folded in (see
        # bridge.bridge_settings), and is what everything else reads.
        app.state.base_config = config
        app.state.repository = repository or open_repository(config)
        app.state.config = await effective_config(config, app.state.repository)
        effective = app.state.config

        # One for addresses chosen by strangers, one for the services this
        # bridge is configured to use (which may be on its own network).
        app.state.http_client = public_client()
        app.state.service_client = httpx.AsyncClient(timeout=15.0)

        app.state.handle_policy = build_handle_policy(effective)
        await refresh_grant_domains(app)
        app.state.handle_prober = build_handle_prober(app.state.service_client, effective)

        app.state.synapse = synapse or SynapseClient(
            config.synapse.base_url, as_token=config.appservice.as_token, admin_token=config.synapse.admin_token
        )
        await _wait_for_synapse_ready(app.state.synapse, config.synapse.base_url)
        await load_domain_bots(app)
        await _ensure_bot_user(app.state.synapse, effective)
        app.state.e2ee = await _start_e2ee(app, config)

        app.state.firehose = Firehose(app.state.repository)
        app.state.record_sources = RecordSources()
        register_matrix_sources(app.state.record_sources, app.state.synapse, bot_mxid=bot_mxid(config))
        app.state.pds = Pds(
            repository=app.state.repository,
            firehose=app.state.firehose,
            sources=app.state.record_sources,
            handle_policy=app.state.handle_policy,
            handle_prober=app.state.handle_prober,
            http_client=app.state.service_client,
            public_base_url=config.bridge.public_base_url,
            plc_directory=config.atproto.plc_directory,
            relays=effective.atproto.relays,
            user_exists=matrix_user_exists(app.state.synapse),
            domain_handle=lambda mxid: domain_handle_problem(app, mxid),
        )
        for account, endpoint, expected in await app.state.pds.accounts_on_other_endpoint():
            logger.warning(
                "%s (%s) was registered with PDS endpoint %s, not %s, the configured address of its domain. "
                "The network will keep looking for it at the old address until its identity is updated.",
                account.did,
                account.matrix_user_id,
                endpoint,
                expected,
            )

        for claim, rejection in await audit_handle_claims(app.state.repository, app.state.handle_policy):
            logger.warning(
                "Handle %s held by %s is no longer allowed by the current handle policy: %s",
                app.state.handle_policy.handle_for_label(claim.label),
                claim.matrix_user_id,
                rejection.message,
            )

        self_check_task = (
            asyncio.create_task(_wildcard_self_check(app.state.handle_prober, app.state.handle_policy.domains))
            if app.state.handle_prober is not None
            else None
        )
        relay_task = asyncio.create_task(_announce_to_relays(app.state.pds, app.state.repository))
        app.state.background_tasks = set()
        app.state.jetstream = JetstreamFeed(app, config.atproto.jetstream_urls)
        jetstream_task = asyncio.create_task(app.state.jetstream.run())
        notifications_task = asyncio.create_task(notification_loop(app))
        catch_up_task = asyncio.create_task(catch_up_loop(app))
        bridge_info_task = asyncio.create_task(refresh_all_bridge_info(app))
        chat_task = asyncio.create_task(chat_loop(app))
        declarations_task = asyncio.create_task(ensure_all_declarations(app))
        room_settings_task = asyncio.create_task(_startup_room_passes(app))
        profile_sync_task = asyncio.create_task(profile_sync_loop(app))
        tasks = (
            self_check_task, relay_task, jetstream_task, notifications_task, catch_up_task, bridge_info_task,
            chat_task, declarations_task, room_settings_task, profile_sync_task,
        )
        try:
            yield
        finally:
            for task in (*tasks, *app.state.background_tasks):
                if task is not None:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            if app.state.e2ee is not None:
                await app.state.e2ee.stop()
            await app.state.http_client.aclose()
            await app.state.service_client.aclose()
            await app.state.synapse.aclose()
            if owns_repository:
                await app.state.repository.close()

    app = FastAPI(
        title="matrix-appservice-atproto",
        description="Native Matrix <-> ATProto bridge",
        lifespan=lifespan,
    )
    app.state.additional_domain_paths = additional_domain_path
    app.add_middleware(PublicCors)
    app.add_middleware(WidgetCors)
    app.add_middleware(AdditionalDomainHosts)
    app.add_middleware(AdditionalLabelHosts)
    app.include_router(atproto_router)
    app.include_router(xrpc_router)
    app.include_router(admin_router)
    app.include_router(appservice_router)
    app.include_router(widget_router)
    app.include_router(widget_browse_router)
    app.include_router(widget_actions_router)
    app.add_exception_handler(PdsError, pds_error_handler)
    return app
