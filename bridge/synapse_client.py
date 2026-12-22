"""Async wrapper around the Synapse Client-Server API.

Every interaction this bridge has with Matrix goes through this client,
authenticated with the AppService's ``as_token`` and acting as the bot (or,
later, a ghost) via ``user_id=`` impersonation. It is a thin, typed
wrapper: it knows nothing about ATProto or Profile Rooms.

An additional domain's bot (see ``bridge.domain_bots``) has a registration
and ``as_token`` of its own: a request acting as it uses that token, and in
a room that bot is in for the bridge, whatever is done there as the
primary bot is done as that bot instead (``set_room_bot``).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

_NO_PROPAGATION = {"org.matrix.msc4069.propagate": "false"}


class SynapseError(Exception):
    """Raised when Synapse returns an error response."""

    def __init__(self, status_code: int, errcode: str | None, error: str | None) -> None:
        self.status_code = status_code
        self.errcode = errcode
        self.error = error
        super().__init__(f"Synapse error {status_code} {errcode}: {error}")


@dataclass(frozen=True)
class MediaDownload:
    content: bytes
    content_type: str
    # As the media repository reports it, including the uploader's filename.
    content_disposition: str | None = None


class SynapseClient:
    def __init__(
        self, base_url: str, *, as_token: str, admin_token: str | None = None, timeout: float = 15.0
    ) -> None:
        self._as_token = as_token
        self._admin_token = admin_token
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout)
        # Fetched once and cached -- see _is_pre_v12_default.
        self._default_room_version: str | None = None
        # Additional domains' bots: their as_tokens by MXID, and the rooms
        # each one stands in for the primary bot in (see set_room_bot).
        self._primary_bot = ""
        self._bot_tokens: dict[str, str] = {}
        self._room_bots: dict[str, str] = {}
        # Bot encryption (bridge.e2ee), when bridge.encryption is on: the
        # primary bot's sends are encrypted in encrypted rooms, and events it
        # fetches are decrypted.
        self.e2ee: Any = None

    def set_domain_bots(self, primary_bot: str, tokens: dict[str, str]) -> None:
        """``tokens``: each additional domain bot's ``as_token``, by MXID."""
        self._primary_bot = primary_bot
        self._bot_tokens = dict(tokens)

    def set_room_bot(self, room_id: str, bot: str | None) -> None:
        """In ``room_id``, act as ``bot`` whenever asked to act as the
        primary bot (``None``: as the primary bot again)."""
        if bot:
            self._room_bots[room_id] = bot
        else:
            self._room_bots.pop(room_id, None)

    def room_bot(self, room_id: str) -> str | None:
        """The additional domain bot acting for the primary bot in ``room_id``."""
        return self._room_bots.get(room_id)

    def acting_user(self, as_user_id: str | None, room_id: str | None = None) -> str | None:
        """Who a request asked to act as ``as_user_id`` in ``room_id``
        really acts as."""
        if room_id and as_user_id and as_user_id == self._primary_bot:
            return self._room_bots.get(room_id, as_user_id)
        return as_user_id

    def _bot_encrypts(self, room_id: str, as_user_id: str | None) -> bool:
        """Whether a request as ``as_user_id`` in ``room_id`` is the primary
        bot's own, made with its encryption device. A domain bot has none."""
        if self.e2ee is None or not as_user_id:
            return False
        return self.acting_user(as_user_id, room_id) == getattr(self.e2ee, "bot_mxid", None)

    async def _previous_mentions(self, room_id: str, event_id: str, as_user_id: str) -> dict[str, Any] | None:
        """The ``m.mentions`` of the version an edit of ``event_id``
        replaces: the newest edit the server bundles with it, or else the
        original. ``None`` when that can't be read (gone, encrypted, or
        the homeserver didn't answer)."""
        try:
            event = await self.get_event(room_id, event_id, as_user_id=as_user_id)
            if not isinstance(event, dict):
                return None
            latest = ((event.get("unsigned") or {}).get("m.relations") or {}).get("m.replace")
            if isinstance(latest, dict) and "content" not in latest and isinstance(latest.get("event_id"), str):
                # Older servers bundle only the edit's ID.
                latest = await self.get_event(room_id, latest["event_id"], as_user_id=as_user_id)
        except (SynapseError, httpx.HTTPError):
            return None
        return version_mentions(event, latest)

    async def _encrypt_for_bot(self, room_id: str, event_type: str, content: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """``bridge.e2ee``'s encrypt_if_needed; on failure the event goes out
        unencrypted, as it did before bot encryption existed."""
        try:
            return await self.e2ee.encrypt_if_needed(room_id, event_type, content)
        except Exception:
            logger.warning("Could not encrypt the bot's %s in %s, sending it unencrypted", event_type, room_id, exc_info=True)
            return event_type, content

    def _token_for(self, user_id: str | None) -> str:
        return self._bot_tokens.get(user_id or "", self._as_token)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        authenticated: bool = True,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        as_user_id: str | None = None,
        room_id: str | None = None,
        token_of: str | None = None,
        timeout: float | None = None,
    ) -> Any:
        """``room_id``: the room the request is about, if any (see
        ``acting_user``). ``token_of``: authenticate with that user's
        registration although not acting as them."""
        as_user_id = self.acting_user(as_user_id, room_id)
        token = self._token_for(token_of or as_user_id)
        headers = {"Authorization": f"Bearer {token}"} if authenticated else {}
        request_params = dict(params or {})
        if as_user_id:
            request_params["user_id"] = as_user_id
        response = await self._client.request(
            method, path, headers=headers, params=request_params, json=json_body,
            timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
        )
        if response.status_code >= 400:
            try:
                body = response.json()
            except ValueError:
                body = {}
            raise SynapseError(response.status_code, body.get("errcode"), body.get("error"))
        return response.json() if response.content else {}

    async def get_versions(self) -> dict[str, Any]:
        """Public and side-effect-free: used as a startup readiness probe."""
        return await self._request("GET", "/_matrix/client/versions", authenticated=False)

    async def _is_pre_v12_default(self) -> bool:
        """Whether rooms this homeserver creates by default predate room
        version 12, which changed how a room's creator relates to its power
        levels (see ``create_room``). Unknown counts as pre-v12, the older
        and far more common behaviour."""
        if self._default_room_version is None:
            try:
                caps = await self._request("GET", "/_matrix/client/v3/capabilities")
                self._default_room_version = caps.get("capabilities", {}).get("m.room_versions", {}).get("default") or "1"
            except SynapseError:
                self._default_room_version = "1"
        try:
            return int(self._default_room_version) < 12
        except ValueError:
            return True

    async def register_appservice_user(self, localpart: str, *, server_name: str | None = None) -> str:
        """Provision a user in the AppService's namespace. Returns the full
        MXID. ``server_name``: an additional domain bot's, registered with
        that bot's own registration."""
        body = await self._request(
            "POST",
            "/_matrix/client/v3/register",
            json_body={"type": "m.login.application_service", "username": localpart, "inhibit_login": True},
            token_of=f"@{localpart}:{server_name}" if server_name else None,
        )
        return body["user_id"]

    async def set_display_name(self, user_id: str, display_name: str, *, propagate: bool = True) -> None:
        """``propagate=False``: don't copy it into the user's rooms (MSC4069, on
        a homeserver that has it; others ignore it)."""
        await self._request(
            "PUT",
            f"/_matrix/client/v3/profile/{user_id}/displayname",
            json_body={"displayname": display_name},
            params=None if propagate else _NO_PROPAGATION,
            as_user_id=user_id,
        )

    async def set_avatar_url(self, user_id: str, mxc_uri: str) -> None:
        await self._request(
            "PUT",
            f"/_matrix/client/v3/profile/{user_id}/avatar_url",
            json_body={"avatar_url": mxc_uri},
            as_user_id=user_id,
        )

    async def get_profile(self, user_id: str) -> dict[str, Any]:
        """Returns ``{"displayname": ..., "avatar_url": "mxc://..."}`` (keys may be absent)."""
        return await self._request("GET", f"/_matrix/client/v3/profile/{user_id}")

    async def create_room(
        self,
        *,
        as_user_id: str,
        name: str | None = None,
        topic: str | None = None,
        invite: list[str] | None = None,
        avatar_mxc: str | None = None,
        room_type: str | None = None,
        power_level_users: dict[str, int] | None = None,
        power_level_events: dict[str, int] | None = None,
        invite_level: int | None = None,
        is_direct: bool = False,
        preset: str = "private_chat",
        predecessor: dict[str, str] | None = None,
        join_rule: str | None = None,
        join_rule_allow: list[dict[str, Any]] | None = None,
        history_visibility: str | None = None,
    ) -> str:
        """Create an invite-only room as ``as_user_id``. Returns the room ID.

        ``preset`` is ``private_chat`` or ``trusted_private_chat`` (the
        latter gives everyone invited at creation the creator's own level).

        ``join_rule`` (e.g. ``"knock"``) and ``history_visibility`` (e.g.
        ``"world_readable"``), if given, override the preset's.
        ``join_rule_allow`` is the ``allow`` list for a ``restricted`` or
        ``knock_restricted`` join rule.

        ``power_level_users``/``power_level_events`` are applied on top of
        the defaults, and ``invite_level``, if given, is the room's
        ``invite`` power level. The creator must not be given a level in a v12+ room
        (the server rejects it: creators are implicitly above every level
        there) but MUST be listed in an older one (Synapse rejects a
        ``users`` override that omits them), so that is handled here.
        """
        body: dict[str, Any] = {"preset": preset, "is_direct": is_direct}
        if name:
            body["name"] = name
        if topic:
            body["topic"] = topic
        if invite:
            body["invite"] = invite
        initial_state: list[dict[str, Any]] = []
        if avatar_mxc:
            initial_state.append({"type": "m.room.avatar", "state_key": "", "content": {"url": avatar_mxc}})
        if join_rule:
            join_rules_content: dict[str, Any] = {"join_rule": join_rule}
            if join_rule_allow:
                join_rules_content["allow"] = join_rule_allow
            initial_state.append({"type": "m.room.join_rules", "state_key": "", "content": join_rules_content})
        if history_visibility:
            initial_state.append(
                {"type": "m.room.history_visibility", "state_key": "", "content": {"history_visibility": history_visibility}}
            )
        if initial_state:
            body["initial_state"] = initial_state
        # `predecessor` ({"room_id", "event_id"}) marks the new room as the
        # continuation of an old one, as a room upgrade does.
        creation_content: dict[str, Any] = {}
        if room_type:
            creation_content["type"] = room_type
        if predecessor:
            creation_content["predecessor"] = predecessor
        if creation_content:
            body["creation_content"] = creation_content
        override: dict[str, Any] = {}
        if power_level_users:
            users = dict(power_level_users)
            if await self._is_pre_v12_default():
                users.setdefault(as_user_id, 100)
            override["users"] = users
        if power_level_events:
            override["events"] = dict(power_level_events)
        if invite_level is not None:
            override["invite"] = int(invite_level)
        if override:
            body["power_level_content_override"] = override
        result = await self._request("POST", "/_matrix/client/v3/createRoom", json_body=body, as_user_id=as_user_id)
        return result["room_id"]

    async def invite_user(self, room_id: str, user_id: str, *, as_user_id: str, is_direct: bool = False) -> None:
        """``is_direct`` marks the invite as one to a direct message, which
        is what makes the invitee's client file the room as a DM."""
        body: dict[str, Any] = {"user_id": user_id}
        if is_direct:
            body["is_direct"] = True
        await self._request(
            "POST", f"/_matrix/client/v3/rooms/{room_id}/invite", json_body=body, as_user_id=as_user_id, room_id=room_id
        )

    async def join_room(
        self, room_id: str, *, as_user_id: str, timeout: float | None = None, as_itself: bool = False
    ) -> None:
        """``timeout``: seconds to wait, in place of the client's default (a
        big space can take the homeserver longer). ``as_itself``: the
        primary bot joins even a room a domain bot acts in, in place of
        that domain bot (see ``acting_user``)."""
        await self._request(
            "POST", f"/_matrix/client/v3/join/{room_id}", as_user_id=as_user_id,
            room_id=None if as_itself else room_id, timeout=timeout,
        )

    async def leave_room(self, room_id: str, *, as_user_id: str) -> None:
        await self._request("POST", f"/_matrix/client/v3/rooms/{room_id}/leave", as_user_id=as_user_id, room_id=room_id)

    async def forget_room(self, room_id: str, *, as_user_id: str) -> None:
        """Forget a room already left, so it drops out of the room list."""
        await self._request("POST", f"/_matrix/client/v3/rooms/{room_id}/forget", as_user_id=as_user_id, room_id=room_id)

    async def get_account_data(self, user_id: str, event_type: str) -> dict[str, Any] | None:
        """``user_id``'s global account data of ``event_type``, or ``None``
        if it has none."""
        try:
            return await self._request(
                "GET", f"/_matrix/client/v3/user/{quote(user_id, safe='@:')}/account_data/{event_type}", as_user_id=user_id
            )
        except SynapseError as exc:
            if exc.status_code == 404:
                return None
            raise

    async def set_account_data(self, user_id: str, event_type: str, content: dict[str, Any]) -> None:
        await self._request(
            "PUT",
            f"/_matrix/client/v3/user/{quote(user_id, safe='@:')}/account_data/{event_type}",
            json_body=content,
            as_user_id=user_id,
        )

    async def get_joined_members(self, room_id: str, *, as_user_id: str) -> list[str]:
        result = await self._request(
            "GET", f"/_matrix/client/v3/rooms/{room_id}/joined_members", as_user_id=as_user_id, room_id=room_id
        )
        return list(result.get("joined", {}).keys())

    async def send_message_event(
        self,
        room_id: str,
        content: dict[str, Any],
        *,
        as_user_id: str,
        ts: int | None = None,
        event_type: str = "m.room.message",
    ) -> str:
        """Send a message event. ``ts`` (Unix milliseconds) uses the
        AppService "timestamp massaging" parameter to show the event at
        that time -- a mirrored post's own posting time -- rather than
        whenever the bridge happened to process it. Every
        ``m.room.message`` carries ``m.mentions`` (see
        ``with_mentions_default``)."""
        if event_type == "m.room.message":
            content = with_mentions_default(content)
        replaced = edited_event_id(content)
        if replaced:
            # m.new_content keeps everyone the new version mentions; the
            # top level names only who it newly mentions (see
            # newly_mentioned). If the version it replaces can't be read,
            # nobody is notified rather than everyone again.
            new_content = {"m.mentions": content.get("m.mentions") or {}, **content["m.new_content"]}
            previous = await self._previous_mentions(room_id, replaced, as_user_id)
            content = {**content, "m.new_content": new_content,
                       "m.mentions": {} if previous is None else newly_mentioned(new_content["m.mentions"], previous)}
        if self._bot_encrypts(room_id, as_user_id):
            event_type, content = await self._encrypt_for_bot(room_id, event_type, content)
        result = await self._request(
            "PUT",
            f"/_matrix/client/v3/rooms/{room_id}/send/{quote(event_type, safe='')}/{uuid.uuid4().hex}",
            json_body=content,
            params={"ts": ts} if ts is not None else None,
            as_user_id=as_user_id, room_id=room_id,
        )
        return result["event_id"]

    async def send_reaction(self, room_id: str, event_id: str, key: str, *, as_user_id: str) -> str:
        """React to ``event_id`` with the emoji ``key``. Returns the
        reaction's own event ID (what a redaction of it targets)."""
        content = {"m.relates_to": {"rel_type": "m.annotation", "event_id": event_id, "key": key}}
        return await self.send_message_event(room_id, content, as_user_id=as_user_id, event_type="m.reaction")

    async def set_profile_field(self, user_id: str, key: str, value: Any) -> None:
        """Set an arbitrary profile field via MSC4133 (Extensible
        Profiles). Raises ``SynapseError`` on a homeserver without it."""
        await self._request(
            "PUT",
            f"/_matrix/client/v3/profile/{user_id}/{quote(key, safe='')}",
            json_body={key: value},
            as_user_id=user_id,
        )

    async def delete_profile_field(self, user_id: str, key: str) -> None:
        """Remove an MSC4133 profile field."""
        await self._request(
            "DELETE", f"/_matrix/client/v3/profile/{user_id}/{quote(key, safe='')}", as_user_id=user_id
        )

    async def redact_event(self, room_id: str, event_id: str, *, as_user_id: str, reason: str | None = None) -> None:
        await self._request(
            "PUT",
            f"/_matrix/client/v3/rooms/{room_id}/redact/{event_id}/{uuid.uuid4().hex}",
            json_body={"reason": reason} if reason else {},
            as_user_id=as_user_id, room_id=room_id,
        )

    async def kick_user(self, room_id: str, user_id: str, *, as_user_id: str, reason: str | None = None) -> None:
        body: dict[str, Any] = {"user_id": user_id}
        if reason:
            body["reason"] = reason
        await self._request(
            "POST", f"/_matrix/client/v3/rooms/{room_id}/kick", json_body=body, as_user_id=as_user_id, room_id=room_id
        )

    async def send_state_event(
        self, room_id: str, event_type: str, content: dict[str, Any], *, as_user_id: str, state_key: str = ""
    ) -> None:
        await self._request(
            "PUT",
            f"/_matrix/client/v3/rooms/{room_id}/state/{event_type}/{quote(state_key, safe='')}",
            json_body=content,
            as_user_id=as_user_id, room_id=room_id,
        )

    async def resolve_room_alias(self, alias: str) -> str:
        """The room ID an alias points to."""
        result = await self._request("GET", f"/_matrix/client/v3/directory/room/{quote(alias, safe='')}")
        return str(result["room_id"])

    async def get_room_state(
        self, room_id: str, event_type: str, state_key: str = "", *, as_user_id: str
    ) -> dict[str, Any] | None:
        """The content of one current state event, or ``None`` if the room
        has no such state. Any other failure raises."""
        try:
            return await self._request(
                "GET",
                f"/_matrix/client/v3/rooms/{room_id}/state/{event_type}/{quote(state_key, safe='')}",
                as_user_id=as_user_id, room_id=room_id,
            )
        except SynapseError as exc:
            if exc.status_code == 404:
                return None
            raise

    async def get_full_state(self, room_id: str, *, as_user_id: str) -> list[dict[str, Any]]:
        """Every current state event of a room."""
        path = f"/_matrix/client/v3/rooms/{room_id}/state"
        return await self._request("GET", path, as_user_id=as_user_id, room_id=room_id) or []

    async def get_event(
        self, room_id: str, event_id: str, *, as_user_id: str, decrypt: bool = False
    ) -> dict[str, Any] | None:
        """A single event, or ``None`` if it doesn't exist (or isn't
        visible). Any other failure raises -- callers rebuilding records
        from events rely on "missing" and "couldn't ask" staying distinct.
        ``decrypt``: with the bot's encryption on (``bridge.e2ee``), an
        encrypted event fetched as the bot comes back decrypted. Only for
        reading the bot's own messages (a warning a "confirm" replies to),
        never for anything that could be published."""
        try:
            event = await self._request(
                "GET", f"/_matrix/client/v3/rooms/{room_id}/event/{event_id}", as_user_id=as_user_id, room_id=room_id
            )
        except SynapseError as exc:
            if exc.status_code == 404:
                return None
            raise
        if (
            decrypt
            and isinstance(event, dict)
            and event.get("type") == "m.room.encrypted"
            and self._bot_encrypts(room_id, as_user_id)
        ):
            # E.g. the bot's own encrypted warning a "confirm" replies to.
            decrypted = await self.e2ee.decrypt({**event, "room_id": event.get("room_id") or room_id})
            if decrypted is not None:
                return decrypted
        return event

    async def get_relations(
        self, room_id: str, event_id: str, rel_type: str, *, as_user_id: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        """The events relating to ``event_id`` with ``rel_type`` (the first
        page, newest first): the spec's relations endpoint, not anything
        Synapse-only."""
        result = await self._request(
            "GET",
            f"/_matrix/client/v1/rooms/{room_id}/relations/{quote(event_id, safe='')}/{quote(rel_type, safe='')}",
            params={"limit": str(limit)},
            as_user_id=as_user_id, room_id=room_id,
        )
        chunk = (result or {}).get("chunk")
        return chunk if isinstance(chunk, list) else []

    async def latest_relation(
        self, room_id: str, event_id: str, rel_type: str, event_type: str, *, as_user_id: str
    ) -> dict[str, Any] | None:
        """The newest event of ``event_type`` relating to ``event_id`` with
        ``rel_type``, or ``None``: one event, newest first."""
        result = await self._request(
            "GET",
            f"/_matrix/client/v1/rooms/{room_id}/relations/{quote(event_id, safe='')}"
            f"/{quote(rel_type, safe='')}/{quote(event_type, safe='')}",
            params={"limit": "1", "dir": "b"},
            as_user_id=as_user_id, room_id=room_id,
        )
        chunk = (result or {}).get("chunk")
        return chunk[0] if isinstance(chunk, list) and chunk and isinstance(chunk[0], dict) else None

    async def upload_media(self, data: bytes, content_type: str, filename: str, *, as_user_id: str) -> str:
        """Upload to the homeserver's media repository. Returns the ``mxc://`` URI."""
        response = await self._client.post(
            "/_matrix/media/v3/upload",
            headers={"Authorization": f"Bearer {self._token_for(as_user_id)}", "Content-Type": content_type},
            params={"filename": filename, "user_id": as_user_id},
            content=data,
        )
        if response.status_code >= 400:
            try:
                body = response.json()
            except ValueError:
                body = {}
            raise SynapseError(response.status_code, body.get("errcode"), body.get("error"))
        return response.json()["content_uri"]

    async def download_media(self, mxc: str) -> MediaDownload | None:
        """A media item via the authenticated media API, or ``None`` if it
        doesn't exist. Any other failure raises."""
        server_name, _, media_id = mxc.removeprefix("mxc://").partition("/")
        if not mxc.startswith("mxc://") or not server_name or not media_id or "/" in media_id:
            return None
        response = await self._client.get(
            f"/_matrix/client/v1/media/download/{quote(server_name, safe=':')}/{quote(media_id, safe='')}",
            headers={"Authorization": f"Bearer {self._as_token}"},
        )
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            try:
                body = response.json()
            except ValueError:
                body = {}
            raise SynapseError(response.status_code, body.get("errcode"), body.get("error"))
        return MediaDownload(
            content=response.content,
            content_type=response.headers.get("content-type", "application/octet-stream"),
            content_disposition=response.headers.get("content-disposition"),
        )

    async def get_last_event_id(self, room_id: str, *, as_user_id: str) -> str | None:
        """The most recent event in the room, for a replacement room's
        ``predecessor`` link."""
        try:
            result = await self._request(
                "GET",
                f"/_matrix/client/v3/rooms/{room_id}/messages",
                params={"dir": "b", "limit": 1},
                as_user_id=as_user_id,
                room_id=room_id,
            )
        except SynapseError:
            return None
        chunk = result.get("chunk") or []
        return chunk[0].get("event_id") if chunk else None

    async def verify_openid_token(self, access_token: str, *, host: str | None = None) -> str | None:
        """The ``@user:server`` a Matrix OpenID token (what a widget gets
        from its client) belongs to, or ``None`` if it isn't valid. Asks
        this homeserver's own ``openid/userinfo`` endpoint, which needs no
        authentication of our own; only tokens for this homeserver's users
        are ever checked, so no federation lookup is needed.

        ``host``: the server name the token was issued for, when it is
        another name of this homeserver than the one ``base_url`` answers
        as. A homeserver serving several names (Synaxis does) only knows a
        token when asked under the name it was issued for."""
        try:
            response = await self._client.get(
                "/_matrix/federation/v1/openid/userinfo", params={"access_token": access_token},
                headers={"Host": host} if host else None,
            )
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        try:
            sub = response.json().get("sub")
        except ValueError:
            return None
        return sub if isinstance(sub, str) else None

    async def is_server_admin(self, user_id: str) -> bool:
        """Whether ``user_id`` is a Synapse server admin. Always False
        without an admin token to ask with."""
        if not self._admin_token:
            return False
        response = await self._client.get(
            f"/_synapse/admin/v2/users/{quote(user_id, safe='@:')}",
            headers={"Authorization": f"Bearer {self._admin_token}"},
        )
        return response.status_code == 200 and bool(response.json().get("admin"))


def with_mentions_default(content: dict[str, Any]) -> dict[str, Any]:
    """``content`` with an empty ``m.mentions`` unless it has its own, and
    the same for an edit's ``m.new_content``. Under intentional mentions,
    clients and push rules only fall back to matching a user's name in the
    text when the key is missing, so an empty one keeps a bot reply or
    mirrored post that happens to contain someone's name from highlighting
    for them (as in matrix-appservice-activitypub). A message that is meant
    to reach someone (a notification) sets its own."""
    content = {"m.mentions": {}, **content}
    new_content = content.get("m.new_content")
    if isinstance(new_content, dict) and "m.mentions" not in new_content:
        content["m.new_content"] = {**new_content, "m.mentions": content["m.mentions"]}
    return content


def edited_event_id(content: dict[str, Any]) -> str | None:
    """The event an edit (``m.replace`` with ``m.new_content``) replaces."""
    relates = content.get("m.relates_to")
    if not isinstance(content.get("m.new_content"), dict) or not isinstance(relates, dict):
        return None
    if relates.get("rel_type") != "m.replace" or not isinstance(relates.get("event_id"), str):
        return None
    return relates["event_id"]


def newly_mentioned(new: Any, previous: Any) -> dict[str, Any]:
    """An edit's top-level ``m.mentions`` under intentional mentions: only
    the users (and ``@room``) this version mentions that the version it
    replaces didn't. Repeating the full list would make push rules
    notify the people already mentioned all over again."""
    new = new if isinstance(new, dict) else {}
    previous = previous if isinstance(previous, dict) else {}
    seen = previous.get("user_ids") if isinstance(previous.get("user_ids"), list) else []
    users = new.get("user_ids") if isinstance(new.get("user_ids"), list) else []
    out: dict[str, Any] = {}
    fresh = [u for u in dict.fromkeys(users) if u not in seen]
    if fresh:
        out["user_ids"] = fresh
    if new.get("room") is True and previous.get("room") is not True:
        out["room"] = True
    return out


def version_mentions(original: Any, latest_edit: Any) -> dict[str, Any] | None:
    """The ``m.mentions`` of an event's current version: its newest edit's
    ``m.new_content`` if it has one, else its own content. ``None`` when
    the version can't be read (an encrypted event, say)."""
    if isinstance(latest_edit, dict):
        new_content = (latest_edit.get("content") or {}).get("m.new_content")
        return (new_content.get("m.mentions") or {}) if isinstance(new_content, dict) else None
    if not isinstance(original, dict) or original.get("type") == "m.room.encrypted":
        return None
    content = original.get("content")
    return (content.get("m.mentions") or {}) if isinstance(content, dict) else None
