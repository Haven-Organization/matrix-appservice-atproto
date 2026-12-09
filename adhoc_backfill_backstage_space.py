"""One-off backfill: move existing ghost rooms and ghosts onto the backstage space.

With ``bridge.backstage_space_enabled`` on, rooms convert by themselves the
first time a ghost needs in (``bridge.backstage_space.ensure_ghost_access``).
This script does the same for every existing room in one pass:

- Remote User Rooms (``repository.list_remote_accounts()``).
- Local users' Profile Rooms (``repository.list_accounts()``), which ghosts
  join when they reply there.

Chat rooms, notifications rooms and users' spaces are left alone, as
everywhere else in ``bridge.backstage_space``.

Each additional domain's bot (``bridge.domain_bots``) is added to the space
too, as the bridge itself does at startup, so it can join those rooms to
invite its own users. It is always invited by the bot, even with
``--public-join``.

Run natively, as the bridge's own user:

    python adhoc_backfill_backstage_space.py [--public-join] [path/to/config.yaml]

``bridge.backstage_space_enabled`` must already be on; the script refuses to
run otherwise.

``--public-join`` halves the member events of the ghost phase: instead of
the bot inviting each ghost into the space, the space's join rule is set to
``public`` just long enough for every ghost to join with one event, then
set back. While it is public, anyone who knows the space's room ID could
join it too, which would let them join every room that trusts it. The
window covers only the ghost-joining phase and is closed again even if the
run fails partway.
"""

from __future__ import annotations

import asyncio
import sys
import types

from bridge.backstage_space import (
    close_backstage_space,
    ensure_backstage_space,
    join_domain_bots_to_backstage_space,
    join_ghost_to_backstage_space,
    maybe_upgrade_join_rule,
    open_backstage_space_publicly,
)
from bridge.config import ConfigError, load_config
from bridge.domain_bots import domain_bots
from bridge.ghost_ids import did_for_ghost
from bridge.storage import open_repository
from bridge.synapse_client import SynapseClient, SynapseError


async def _in_scope_rooms(repository) -> dict[str, str]:
    """Every room this applies to, as ``{room_id: label}``."""
    rooms: dict[str, str] = {}
    for remote in await repository.list_remote_accounts():
        if remote.room_id:
            rooms[remote.room_id] = f"Remote User Room ({remote.handle})"
    for account in await repository.list_accounts():
        if account.profile_room_id:
            rooms[account.profile_room_id] = f"Profile Room ({account.matrix_user_id})"
    return rooms


async def _ghosts_by_room(app, rooms: dict[str, str], bot: str) -> tuple[dict[str, list[str]], set[str]]:
    """The ghosts in each readable room, plus every distinct ghost, collected
    up front so the ``--public-join`` window covers only the joining."""
    ghosts_by_room: dict[str, list[str]] = {}
    every_ghost: set[str] = set()
    for room_id, label in rooms.items():
        try:
            members = await app.state.synapse.get_joined_members(room_id, as_user_id=bot)
        except SynapseError as exc:
            print(f"  SKIP  {room_id} ({label}): could not list members: {exc}")
            continue
        ghosts = [member for member in members if did_for_ghost(app, member) is not None]
        ghosts_by_room[room_id] = ghosts
        every_ghost.update(ghosts)
    return ghosts_by_room, every_ghost


async def run(config_path: str | None, *, public_join: bool = False) -> int:
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1
    if not config.bridge.backstage_space_enabled:
        print(
            "bridge.backstage_space_enabled is off. Turn it on in config.yaml, restart the bridge, "
            "then run this again.",
            file=sys.stderr,
        )
        return 1

    repository = open_repository(config)
    synapse = SynapseClient(config.synapse.base_url, as_token=config.appservice.as_token)
    app = types.SimpleNamespace(state=types.SimpleNamespace(config=config, repository=repository, synapse=synapse))
    bot = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    # So requests acting as an additional domain's bot use its own token.
    synapse.set_domain_bots(bot, {mxid: entry.as_token for mxid, entry in domain_bots(config).items()})
    try:
        space_room_id = await ensure_backstage_space(app)
        if space_room_id is None:
            print("Could not find or create the backstage space; stopping.", file=sys.stderr)
            return 1
        print(f"Backstage space: {space_room_id}")

        rooms = await _in_scope_rooms(repository)
        print(f"Found {len(rooms)} room(s) in scope.")
        ghosts_by_room, every_ghost = await _ghosts_by_room(app, rooms, bot)
        print(f"Found {len(every_ghost)} distinct ghost(s) across {len(ghosts_by_room)} readable room(s).")

        joined: set[str] = set()
        if public_join:
            previous = await open_backstage_space_publicly(app, space_room_id)
            print(f"Backstage space set to public (was {previous!r}); joining {len(every_ghost)} ghost(s)...")
            try:
                for ghost in every_ghost:
                    try:
                        await synapse.join_room(space_room_id, as_user_id=ghost)
                        joined.add(ghost)
                    except SynapseError as exc:
                        print(f"    WARN: {ghost} could not join the backstage space: {exc}")
            finally:
                await close_backstage_space(app, space_room_id, previous)
                print(f"Backstage space set back to {previous!r}.")
        else:
            for ghost in every_ghost:
                if await join_ghost_to_backstage_space(app, ghost):
                    joined.add(ghost)

        bots = len(domain_bots(config))
        if bots:
            in_space = await join_domain_bots_to_backstage_space(app)
            print(f"{in_space} of {bots} additional domain bot(s) in the backstage space.")

        upgraded, skipped = 0, len(rooms) - len(ghosts_by_room)
        for room_id in ghosts_by_room:
            label = rooms[room_id]
            if await maybe_upgrade_join_rule(app, room_id):
                print(f"  OK    {room_id} ({label})")
                upgraded += 1
            else:
                print(f"  SKIP  {room_id} ({label}): not allowed, public, or an unrecognized join rule.")
                skipped += 1

        print(f"\nDone. {upgraded} room(s) converted, {skipped} skipped, {len(joined)} ghost(s) in the backstage space.")
        return 0
    finally:
        await synapse.aclose()
        await repository.close()


def main(argv: list[str]) -> int:
    public_join = "--public-join" in argv
    positional = [arg for arg in argv if not arg.startswith("--")]
    return asyncio.run(run(positional[0] if positional else None, public_join=public_join))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
