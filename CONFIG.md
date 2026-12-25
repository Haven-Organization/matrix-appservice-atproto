# Configuration reference

`config.example.yaml` holds only the settings you need to get going. Everything else has a default and is listed here. To change one, add it to your `config.yaml` under the section named in its heading, for example:

```yaml
bridge:
  chat_rooms_as_dms: true

atproto:
  follow_backfill_count: 30
```

The bridge reads `config.yaml` once, at startup, so restart it after a change. The path is the first argument to `main.py`, else the `BRIDGE_CONFIG` environment variable, else `./config.yaml`.

Bridge admins can also change most settings without a restart from the room widget's Admin, Settings page. See [Changing settings from the widget](#changing-settings-from-the-widget).

## Contents

- [In the sample config](#in-the-sample-config)
- [`bridge`](#bridge)
  - [Access and networking](#access-and-networking)
  - [Room access](#room-access)
  - [Publishing videos](#publishing-videos)
  - [Posts from other apps](#posts-from-other-apps)
  - [External post counts](#external-post-counts)
  - [Chat rooms](#chat-rooms)
  - [MSC4501 and related proposals](#msc4501-and-related-proposals)
  - [Bot encryption](#bot-encryption)
- [`synapse`](#synapse)
- [`storage`](#storage)
  - [Moving from SQLite to Postgres](#moving-from-sqlite-to-postgres)
- [`handles`](#handles)
- [`atproto`](#atproto)
  - [Network endpoints](#network-endpoints)
  - [Mirroring](#mirroring)
  - [Notifications](#notifications)
  - [Chat](#chat)
- [`encrypted_media`](#encrypted_media)
- [Changing settings from the widget](#changing-settings-from-the-widget)

---

## In the sample config

These are documented inline in `config.example.yaml` and only summarised here.

| Setting | Default | What it is |
|---|---|---|
| `bridge.domain` | required | Domain handles live under (`alice.<domain>`). |
| `bridge.public_base_url` | required | The PDS's own address. Written into every account's public identity record, so choose it before creating accounts. |
| `bridge.listen_host` / `listen_port` | `127.0.0.1` / `8091` | Where the bridge's HTTP server binds. |
| `bridge.space_name` / `space_avatar_mxc` | `AT Proto` / the bot's avatar | Each user's personal space. |
| `bridge.notifications_room_name` / `notifications_room_avatar_mxc` | `AT Proto Notifications` / the bot's avatar | Each user's notifications room. |
| `bridge.notifications_room_as_dm` | `true` | Create the notifications room as a direct message with the bot. See [below](#bridgenotifications_room_as_dm). |
| `synapse.base_url` | required | Homeserver Client-Server API, as reachable from the bridge. |
| `synapse.server_name` | required | The homeserver's `server_name`. Its users get handles, and those of other homeservers only with a grant (`bridge.third_party_access`). |
| `appservice.registration_path` | required | Where the registration file is written. |
| `appservice.id`, `hs_token`, `as_token` | required | AppService identity and its two secrets. |
| `appservice.bot_localpart` | `bluesky` | The bot's username. |
| `appservice.bot_display_name` / `bot_avatar_mxc` | unset (not managed) | The bot's profile, applied at startup and right away when changed from the widget. |
| `appservice.user_prefix` | `at_` | Username prefix of ghost users. Changing it later orphans existing ghosts and needs the registration regenerated. |
| `appservice.command_prefix` | `]` | What a command starts with when the bot isn't tagged. |
| `appservice.other_command_prefixes` | `[]` | Other bots' command prefixes. A message whose first line is one of them followed directly by a word and a space (or nothing), or by a space (an aside), is never published. Must not include `command_prefix`. See [Sharing a Profile Room with other bridges](FEATURES.md#sharing-a-profile-room-with-other-bridges). |
| `appservice.other_bot_users` | `[]` | Other bots' user IDs. A message tagging one is never published, and their messages are never acted on. They are also trusted as sibling bridges in a shared Profile Room (see [Profile sync](FEATURES.md#profile-sync)). |
| `appservice.other_bridge_users` | `[]` | Regular expressions for other bridges' ghost users, matched against the whole user ID. Their messages and reactions are never acted on or answered. |
| `storage.backend` | `sqlite` | `sqlite` or `postgresql`. See [`storage`](#storage). |
| `storage.data_dir` | `./data` | Where `bridge.db` is kept (SQLite). |
| `handles.reserved` | `[]` | Subdomains nobody may claim as a handle. |
| `handles.domain_handles` | `admins` | Who may take a domain itself as a handle (`example.org`): `admins` or `off`. See [`handles.domain_handles`](#handlesdomain_handles). |
| `logging.level` | `INFO` | Log level. |

Changing `space_name`, `notifications_room_name` or their avatars affects rooms created afterwards; existing ones keep what they have.

---

## `bridge`

### Access and networking

#### `bridge.internal_base_url`

**Default:** `http://<listen_host>:<listen_port>`

The address your homeserver pushes AppService transactions to. It is written into the registration file, so regenerate that after changing it. Set it only when the homeserver can't reach the bridge at the default, which is always the case in Docker (for example `http://bridge:8091` on a shared Docker network).

#### `bridge.admins`

**Default:** `[]`

Matrix user IDs treated as bridge admins. An admin may choose a custom `]backfill` count and replace rooms that aren't their own.

```yaml
bridge:
  admins:
    - "@you:example.org"
```

Synapse server admins count as well if [`synapse.admin_token`](#synapseadmin_token) is set.

#### `bridge.third_party_access`

**Default:** `true`

The master switch for users of other homeservers. On, those a bridge admin has let in with [`]allow`](COMMANDS.md#allow-mxidhomeserver-value) (one user, or everyone on a homeserver) may have identities and use the bridge as a local user does, or with a `matrix-only` grant only join its rooms, with no identity and nothing bridged. Off, nobody of another homeserver may, whatever the grants say; the grants are kept. Without any grant, on changes nothing.

#### `bridge.max_identities_per_user`

**Default:** `5`

How many Bluesky identities one Matrix user may have (`]create profile <handle>`). Bridge admins are never held to it. Lowering it takes nothing away from anyone who already has more.

#### `bridge.profile_sync_interval_minutes`

**Default:** `20`

How often Profile Rooms with profile sync on (`]sync profile`) are checked against their owner's global Matrix profile, which is what catches banner changes. 0 turns the check off; name and avatar changes are still picked up when they reach the room. The check runs 15 seconds past each interval, after matrix-appservice-activitypub's and before matrix-appservice-nostr's.

#### `bridge.allow_db_setting_overrides`

**Default:** `true`

Whether bridge admins may change settings from the widget's Admin, Settings page. Always read from `config.yaml`; with `false` the page is read-only and settings stored there are ignored (not deleted). See [Changing settings from the widget](#changing-settings-from-the-widget).

#### `bridge.admin_token`

**Default:** unset (the endpoints don't exist)

Enables the operator HTTP endpoints under `/_bridge/admin` (create an account, write test records, request a relay crawl) and is the bearer token they require. Never expose `/_bridge/` publicly; `deploy/nginx.conf.example` doesn't.

### Room access

Same settings, names and defaults as matrix-appservice-activitypub. Existing rooms are brought into line with them when the bridge starts, and a single Remote User Room at once by `]refresh`; the invite levels are the exception, applied lazily as described below.

#### `bridge.ghost_room_join_rule`

**Default:** `knock`. One of `knock`, `invite`, `public`.

Join rule of a Remote User Room. With `knock`, anyone on this homeserver can ask to be let in, and the bridge lets them in at once (the room's ghost invites them); joining doesn't follow the account.

#### `bridge.local_profile_room_join_rule`

**Default:** `knock`. One of `knock`, `invite`, `public`.

Join rule of a local user's Profile Room. With `knock`, only the owner's own knock is let in, so they can always get back in; anyone else has to be invited by someone inside.

#### `bridge.profile_room_invite_level`

**Default:** `10`. A whole number from 0 to 100.

The power level needed to invite people into a local user's Profile Room. The default is Haven's "Trusted" level, so a visitor can't invite others but the owner (99) and anyone they trust can. New rooms are created with it; an existing room the bridge made is brought into line the next time someone joins or leaves it (at most once every 6 hours per room), and nobody else's power level changes. A room adopted as a Profile Room (an existing room made your profile) is never changed.

#### `bridge.ghost_room_invite_level`

**Default:** `10`. A whole number from 0 to 100.

The same for Remote User Rooms (not chat rooms): followers stay at 0, so they can't invite others in. Knocks are still let in by the room's ghost.

#### `bridge.world_readable_remote_rooms`

**Default:** `false`

Give Remote User Rooms `history_visibility: world_readable`, so their posts and profile can be previewed without joining or knocking. Independent of the join rule, which still decides how joining works.

#### `bridge.accept_federated_knocks`

**Default:** `false`

Also let in knocks from users on other homeservers. Off, such a knock is left for someone already in the room to answer.

#### `bridge.notifications_room_as_dm`

**Default:** `true`

Whether each user's notifications room is created as a direct message with the bot (a DM invite, so clients file it under "People") or as an ordinary private room. Affects rooms created afterwards; existing ones stay as they are, and `]replace room` in one makes a new room the current way.

If the homeserver forces encryption on new DMs, a notifications DM that comes out encrypted is left at once and an ordinary unencrypted room is made instead, since the bridge can't send encrypted messages unless [`bridge.encryption`](#bridgeencryption) is on.

#### `bridge.backstage_space_enabled`

**Default:** `false`

Keep one hidden "backstage" space that every ghost joins once, and give the rooms ghosts are brought into (Remote User Rooms, and Profile Rooms when a ghost replies in one) a `restricted`/`knock_restricted` join rule that allows that space's members in. A ghost then joins with one membership event instead of an invite plus a join. New Remote User Rooms are created that way; other rooms convert the first time a ghost needs in, keeping any rule already there and never touching a `public` room. A room whose join rule the bridge isn't allowed to change keeps using invites. Chat and notifications rooms are never changed. `adhoc_backfill_backstage_space.py` converts existing rooms up front. The space's room ID is kept in the bot's account data. The bots of [`bridge.additional_domains`](#bridgeadditional_domains) join the space too (at startup, and when this is turned on), so they can get into those rooms to invite their own users.

#### `bridge.widget_requests_per_minute`

**Default:** `120`

Every feed page, search, thread and profile shown in the widget is fetched by the bridge. This is how many of those, plus imports, follows and backfills, one user's widget may ask for each minute. Past it the widget says to wait a minute. `0` means no limit.

#### `bridge.widget_other_homeservers`

**Default:** `false`

Lets users of other homeservers sign in to the widget. Their homeserver is asked who they are (found by `.well-known`, an explicit port or port 8448; SRV records are not looked up). They can only browse, and everything they see is loaded by their own browser from its source, not through this server.

#### `bridge.additional_domains`

**Default:** none

A list of more domains this bridge serves, each at its own address (`public_base_url`, https and no path) and for the users of one homeserver (`matrix_server_name`, by default the same as `domain`). The bridge's Matrix side stays as it is: the same bot, ghosts and rooms. Set in config.yaml only.

Users of that homeserver get their handles on that domain (`@alice:example.com` gets `alice.example.com`), once they may use the bridge: unless the entry is `same_homeserver`, they are users of another homeserver and need a grant ([`]allow`](COMMANDS.md#allow-mxidhomeserver-value)). A grant to users of any other homeserver may also choose this domain (`]allow ... domain example.com`): their new identities then get handles here, with their homeserver after their name as anywhere else (`alice--matrix-org.example.com`), so a plain name here is only ever this domain's own users'. As for `bridge.domain`, that takes a wildcard DNS record and TLS certificate for `*.<domain>` routed to this bridge with the `Host` header kept. Those handle hostnames answer only handle resolution (`/.well-known/atproto-did`) and the bridge's routing check; everything else there answers 404. The same reserved names apply on every domain, and the labels the bridge's own addresses occupy are kept on each. The additional domain's `public_base_url` is the PDS address of the identities on that domain: one created there names it in its DID document, and to the network it is a PDS of its own, with its own `did:web`, `describeServer`, repositories and firehose, answering only for its own accounts (relays are asked to crawl it too). It also serves the widget (`/widget` and `/widget/...`), and the widget in the rooms of this domain's users loads from it (at startup the bridge moves one still loading from another of its addresses); every other path there answers 404. Identities created before keep the address they were registered with, and the bridge goes on serving them there; a warning at startup lists any whose registered address differs from their domain's.

An entry may also have a bot of its own: `as_token` and `hs_token` (both or neither) are the tokens of a second appservice registration whose only user is `@<appservice.bot_localpart>:<matrix_server_name>` (`@bluesky:example.com`). That bot is then who the users of that server name talk to, and so do users of other homeservers whose grant puts their identities on this domain: it joins a room one of them invites it to, greets them there and answers commands. It also runs the rooms the bridge makes for one of them alone, and the primary bot is not in those: their Profile Room (from `]create profile`, the widget's Create Profile or `]replace room`), their space, their notifications room (the bot DM) and the bot's seat in their chat rooms. An existing room they adopt as their Profile Room (the widget's Create Profile) is run by it too, unless the primary bot is in that room already. Ghosts, Remote User Rooms, the backstage space and mirroring stay with the primary bot. When one of its users is let into a room the primary bot runs (a knock, a follow, an import, a rejoin), this bot joins that room (through the backstage space if it can, otherwise invited by the bot or ghost there), gets the room's invite power level if it lacks it, invites them and stays. The room still belongs to the primary bot. Chat rooms are always invited to by their ghost. Rooms made before the bot was set up stay the primary bot's until replaced. Sibling bridges' bots on this server name go in [`appservice.other_bot_users`](#in-the-sample-config) too, so the widget invites those into its users' Profile Rooms. If the bot can't get in, the invite comes from the primary bot or ghost as before. The primary registration's user regexes must then be pinned to `synapse.server_name` (`python -m bridge.appservice` does that when any entry has a bot). [INSTALL.md](INSTALL.md#handles-on-more-domains) has an example registration.

`same_homeserver` says `matrix_server_name` is another name of the bridge's own homeserver (one homeserver serving several server names). Its users are then local users like those of `synapse.server_name`: no grant needed, and their widget sign-in is checked with the bridge's own homeserver. It defaults to true for an entry with a bot's tokens and false otherwise.

```yaml
  additional_domains:
    - domain: example.com
      public_base_url: https://pds.example.com
      # Optional, its own bot (see above):
      as_token: "as_replace_me_too"
      hs_token: "hs_replace_me_too"
      # Optional, another name of this homeserver (see above):
      same_homeserver: true
```

### Publishing videos

#### `bridge.video_conversion_max_mb`

**Default:** `10`. A number of megabytes; `0`, null or blank turns it off.

Bluesky plays only MP4 video. A video you post in another format (WebM, QuickTime) that is no larger than this is converted to MP4 and published as a native video. A larger one, or one that can't be converted, is published as a link card to the file, and the bot says in the post's thread that people on Bluesky may not be able to watch it. Needs `ffmpeg` (with libx264).

The bridges listed in [`encrypted_media.bridges`](#encrypted_mediabridges) share one converted copy: they take turns in that order, waiting [`wait_seconds`](#encrypted_mediawait_seconds) per place, and the one that converts announces the copy to the others with a `software.haven.converted_video` event related to the post. Each bridge remembers the copy, so the same video posted again isn't converted again.

### Posts from other apps

#### `bridge.posts_from_other_apps`

**Default:** `true`

Publish a post its owner made in another network's app, shown in their Profile Room by another bridge's bot with the `software.haven.posted_elsewhere` marker, here too, as if posted from Matrix. Only a bot listed by exact MXID in [`appservice.other_bot_users`](#in-the-sample-config) is trusted with the marker, and only in the owner's own Profile Room; see [FEATURES.md](FEATURES.md#sharing-a-profile-room-with-other-bridges).

### External post counts

#### `bridge.post_counts`

**Default:** `true`

A mirrored post's Matrix reactions only show what Matrix users did. With this on, the bridge also keeps the like, repost, reply and quote counts Bluesky reports for it (`app.bsky.feed.getPosts` on the public AppView), in a hidden `software.haven.post_counts` event the bot sends with an `m.reference` relation to the mirrored post; the newest one is current. They're fetched when a post is imported (by `import`, a backfill, or as the conversation, quoted post or reposted post another one needs, but not when a new post arrives live, which has nothing to count yet) and again when someone here likes, reposts, quotes or replies to it, or takes a like or repost back. Likes and reposts are net of what the post's Matrix reactions already show (a ghost's 👍 or 🔁, or one the bridge sent out for a local user), and `matrix_excluded` names those numbers, so a client adds them to the Matrix count. Nothing is stored while a post has no counts, or when they haven't changed. Turn it off to fetch and store nothing.

#### `bridge.post_counts_refresh_seconds`

**Default:** `300`

The least time between two refreshes of one post's counts. An interaction inside it is picked up by one refresh once it has passed.

### Chat rooms

#### `bridge.chat_rooms_as_dms`

**Default:** `false`

Whether the room for a Bluesky chat is created as a Matrix direct message. Off, it is an ordinary room, listed with your other rooms. On, the invite is marked as a direct message, so clients file the room under "People" with the other account.

Only turn it on if direct messages on your homeserver are **not** end-to-end encrypted by default. The bridge can't read an encrypted room, and a chat in one is not relayed. In Synapse that means `encryption_enabled_by_default_for_room_type` is `off` (its default); clients may also have their own setting for new DMs, though that only applies to rooms a user creates themselves.

Affects rooms created afterwards. An existing chat room can be recreated with `]replace chat`.

### MSC4501 and related proposals

Same settings, names and defaults as matrix-appservice-activitypub. What each one looks like in a room is described in [FEATURES.md](FEATURES.md#msc4501).

Profile Rooms and Remote User Rooms always get the `org.matrix.msc4501.social.profile` room type and an `org.matrix.msc4501.social.profile_user_id` state event; that part isn't configurable.

#### `bridge.use_msc4501_post_event_type`

**Default:** `false`

Mirror remote accounts' posts as `org.matrix.msc4501.social.post` events instead of `m.room.message`. Not recommended yet: a client that doesn't know the event type shows nothing at all.

#### `bridge.set_msc4501_relates_to`

**Default:** `true`

Add `org.matrix.msc4501.social.relates_to` to mirrored reposts and quote-posts, and to replies that are cross-posted outside their thread (a reply sitting in its thread carries only the thread relation). Purely additive on an ordinary message.

#### `bridge.use_msc4501_content_inline`

**Default:** `true`

A mirrored repost says its own content *is* the reposted post (`content_inline`) instead of repeating that content a second time inside the relation. Turn off if a client you care about doesn't handle `content_inline`.

#### `bridge.quote_import_policy`

**Default:** `known`. One of `known`, `always`, `never`.

When a quote-post quotes something that isn't in Matrix yet, whether to import it so the quote can link to a real event:

- `known`: only if the quoted post's author already has a room here.
- `always`: always, creating a room for the author if needed.
- `never`: never; the quote links to bsky.app instead.

A quote is often adversarial, so `always` means making a room for a stranger just because someone followed here quoted them. A plain repost always imports what it reposts, since there is nothing else to show.

#### `bridge.msc4144_per_message_profiles`

**Default:** `true`

The "you reposted" card the bot leaves in a user's Profile Room carries an MSC4144 per-message profile, so it shows as the user's own action. Ignored by clients that don't know MSC4144.

#### `bridge.repost_reaction_grace_seconds`

**Default:** `3`. A number from `0` to `10`.

How long a 🔁 reaction waits before it reposts. MSC4501 clients react 🔁 to a post they repost or quote and also post a repost record in the Profile Room; when that record arrives within the wait, only it goes out (a quote-post for a quote), so the post is reposted or quoted once. `0` reposts at once.

#### `bridge.set_msc4501_profile_room`

**Default:** `false`

Point each ghost's Matrix profile at its room (`org.matrix.msc4501.social.profile_room`). Needs MSC4133 (Extensible Profiles) on the homeserver; in Synapse, `experimental_features.msc4133_enabled: true`.

#### `bridge.msc4607_profile_connections`

**Default:** `false`

Set each ghost's profile connections (MSC4462 with the MSC4607 additions, profile field `fyi.cisnt.connections`): one entry with its Bluesky handle, a `https://bsky.app/profile/...` link, the `atproto` platform and the bot's avatar as the icon. Same homeserver requirement as above. The bot also sends `software.haven.verified_connection` state in the ghost's room (state key: the platform, `atproto`, so each bridge sharing a room has its own), content `{"user_id": <the ghost>, ...}` with the connection's own keys beside it with the same entries, so a client can show them as vouched for by the bridge. They are set when a ghost or its room is made and when its handle changes, never in the background: a ghost from before the setting was turned on gets them when an admin runs `]refresh` on it. Turning it off removes nothing. This replaces `bridge.msc4503_external_handle`, which is gone: an old value is ignored, and an MSC4503 field already on a ghost is left in place.

#### `bridge.use_msc4069_inhibit_propagation`

**Default:** `false`

When a ghost's name and avatar change together, ask the homeserver to copy them into its rooms once (draft MSC4069). Without it, a room can get two member events, one for the name and one for the avatar. Needs `experimental_features.msc4069_profile_inhibit_propagation: true` in Synapse's `homeserver.yaml`; a homeserver without it ignores the request, and nothing changes.

#### `bridge.use_msc4589_formatted_displayname`

**Default:** `false`

Show an author's formatted display name (draft MSC4589), custom emoji as images, in the header line of the bridge's reposts, quotes and replies, when the author is a Matrix user whose name has one and it reads as their plain name. Clients that drop inline images from messages, such as Element X, then show the name without its emoji, so it's off by default; the plain text always keeps the plain name.

### Bot encryption

#### `bridge.encryption`

**Default:** off

Lets the bridge bot read commands sent to it in encrypted rooms and DMs and answer them encrypted, and post into encrypted rooms it serves, such as a notifications room on a homeserver that forces encryption. Only the bot gets a device: ghosts don't, and nothing is ever published from an encrypted room (a decrypted message only counts as a command or a "confirm" reply).

```yaml
bridge:
  encryption:
    enabled: true
    pickle_key: "<a long random string>"
    device_display_name: "Bluesky bridge"
```

- `enabled`: turns it on. Needs the Postgres storage backend (with SQLite the bridge refuses to start) and the homeserver setup in [INSTALL.md](INSTALL.md#bot-encryption).
- `pickle_key`: required when enabled. Encrypts the bot's keys in the database and derives its cross-signing keys, so never change it once set. `config.yaml` only, never shown.
- `device_display_name`: the name of the bot's device as other users see it. Default: the bot's display name.

The bot's keys live in the bridge's own database, in tables named `crypto_*` and `mx_*`. Additional domain bots don't get a device, so they still can't use encrypted rooms. If encryption can't start (for example the homeserver lacks the setup), the bridge logs an error and runs without it.

---

## `synapse`

#### `synapse.admin_token`

**Default:** unset

A Synapse admin access token. It is used for one thing: asking whether a user is a server admin, so that server admins count as bridge admins. Without it, only the users in [`bridge.admins`](#bridgeadmins) are. Leave it unset on a homeserver other than Synapse.

---

## `storage`

The bridge's bookkeeping (accounts and their signing keys, handle claims, follows, the Matrix-event/record map, the PDS's event log) is kept in one of two places. Same data and behaviour either way; no post content or media is stored in either.

#### `storage.backend`

**Default:** `sqlite`. One of `sqlite`, `postgresql`.

- `sqlite`: a single file, `bridge.db`, under `storage.data_dir`. Nothing to set up.
- `postgresql`: the Postgres server described by `storage.postgres`. Useful if you already run Postgres for something else, such as your homeserver, and want one database system to back up.

Switching backends does not move your data by itself; see [Moving from SQLite to Postgres](#moving-from-sqlite-to-postgres).

#### `storage.postgres`

Only read when the backend is `postgresql`. Either give a full connection string, or the separate fields; `dsn` wins if both are present.

```yaml
storage:
  backend: postgresql
  postgres:
    # dsn: "postgresql://matrix_appservice_atproto:replace_me@localhost:5432/matrix_appservice_atproto"
    host: localhost
    port: 5432
    database: matrix_appservice_atproto
    user: matrix_appservice_atproto
    password: "replace_me"
```

| Setting | Default |
|---|---|
| `storage.postgres.dsn` | unset |
| `storage.postgres.host` | `localhost` |
| `storage.postgres.port` | `5432` |
| `storage.postgres.database` | `matrix_appservice_atproto` |
| `storage.postgres.user` | `matrix_appservice_atproto` |
| `storage.postgres.password` | unset |

Create the role and an empty database first; the bridge creates its tables on startup:

```sh
sudo -u postgres createuser --pwprompt matrix_appservice_atproto
sudo -u postgres createdb --owner matrix_appservice_atproto matrix_appservice_atproto
```

The database's locale doesn't matter: the bridge's text columns use byte-order ("C") collation regardless. It needs the `psycopg2` Python package, which `requirements.txt` and the Docker image include (on a distro-packaged install, `python-psycopg2` or `python3-psycopg2`). The bridge uses a single connection, waits up to a minute for the database at startup, and reconnects if the connection is lost later.

### Moving from SQLite to Postgres

`bridge.db` holds every account's signing keys, so an existing install must be migrated, not started empty. With the bridge **stopped**:

1. Create the role and database as above, and add the `storage.postgres` settings to `config.yaml` (leave `backend` as it is for now).
2. Copy the data:

   ```sh
   .venv/bin/python -m bridge.storage migrate config.yaml
   ```

   In Docker: `docker compose run --rm --entrypoint python bridge -m bridge.storage migrate /config/config.yaml`.

   It copies every table in one transaction, checks the row counts, and carries the firehose sequence number over so relays resume where they left off. It refuses to write into a database that already has data, and it only reads `bridge.db`.
3. Set `storage.backend: postgresql` and start the bridge.

Keep `bridge.db` as a backup. There is no tool for the reverse direction.

---

## `handles`

A handle is a real hostname on your domain, so four layers decide which names may be handed out: a built-in list of names any site is likely to care about (`bridge/atproto/reserved_handles.py`), your own `handles.reserved`, a live check that the name isn't another Matrix user's on that domain's homeserver (`alice.example.org` is kept for `@alice:example.org`), and a live check that the hostname reaches this bridge. A name on the built-in list is still open to the Matrix user it belongs to on that domain's homeserver (`@root:example.org` may take `root.example.org`), since their homeserver already gave it to them.

#### `handles.allowed`

**Default:** `[]`

Names from the built-in list you're fine handing out anyway.

```yaml
handles:
  allowed:
    - talk
```

It never overrides `handles.reserved` or the bridge's own hostnames.

#### `handles.verify_routing`

**Default:** `true`

Before granting a handle, the bridge requests a challenge from that exact hostname over the public internet and requires that it is itself what answers. This is what catches a subdomain taken by another service that nobody listed in `reserved`. Leave it on in production. Turn it off only where the bridge can't reach its own public hostnames, such as local development without the wildcard DNS and certificate in place.

#### `handles.domain_handles`

**Default:** `admins`

Who may take a domain itself as a handle: `example.org` rather than `alice.example.org`, for the primary domain or one of `bridge.additional_domains`. A handle like that speaks for the whole site (a project's or organisation's own account), so it is never anyone's by default:

- `admins`: bridge admins (`bridge.admins`, or a server admin when `synapse.admin_token` lets the bridge ask), and only on the domain their own handles are on (`@root:example.com` may take `example.com`, not `example.org`).
- `off`: nobody.

It is asked for like any other handle, by name: `]create profile example.org`, or the widget's Create Profile with that as the handle. Every other check still applies: one holder per domain, and the routing check against `https://example.org/.well-known/atproto-did`, which needs the domain's own web server to pass that path (and `/_bridge/handle-probe/`) to the bridge with the `Host` header kept. See [INSTALL.md](INSTALL.md#the-domain-itself-as-a-handle). A user who isn't allowed is told so before anything is changed.

---

## `atproto`

### Network endpoints

These point at the public ATProto network. Change them only to use a different relay or AppView, or for testing.

#### `atproto.plc_directory`

**Default:** `https://plc.directory`

The did:plc directory new accounts are registered with. The real network uses exactly one; a DID registered anywhere else doesn't exist on Bluesky.

#### `atproto.relays`

**Default:** `["https://bsky.network"]`

Relays asked to crawl this PDS. `bsky.network` is Bluesky's, which is what makes local accounts visible in the Bluesky app. An empty list means posts never leave this server. A few minutes after startup, and after the first account on a new address, the bridge asks each relay whether it knows every account; any it has never heard of (an account announced before the relay subscribed) is announced again, with its profile record rewritten unchanged so the Bluesky app shows its name and avatar.

#### `atproto.jetstream_urls`

**Default:** `wss://jetstream.us-east.bsky.network/subscribe` and `wss://jetstream.us-west.bsky.network/subscribe`

Where followed accounts' new posts, reposts and likes are received from: a list of Jetstream endpoints, each filtered to just the accounts followed here. The bridge listens to all of them at once and acts on an event the first time any delivers it. Keep at least two: a single endpoint can go quiet for some accounts without reporting an error, and everything it misses then arrives only at the next catch-up check (`atproto.catchup_minutes`).

A single `atproto.jetstream_url` from an older config is still accepted.

#### `atproto.appview_url` / `atproto.appview_did`

**Default:** `https://api.bsky.app` / `did:web:api.bsky.app`

The AppView that each account's notifications are read from, and that service's identity.

#### `atproto.chat_url` / `atproto.chat_did`

**Default:** `https://api.bsky.chat` / `did:web:api.bsky.chat`

Bluesky's chat service and its identity.

### Mirroring

#### `atproto.follow_backfill_count`

**Default:** `15`

How many of an account's most recent posts are mirrored when someone here first follows it. Also the count `]backfill` uses when none is given.

#### `atproto.catchup_minutes`

**Default:** `5`

The live feed can lag or miss something, so every this many minutes each followed account is asked directly for anything newer than the last post mirrored (and, every twelfth time, for its current profile). `0` turns the check off.

#### `atproto.max_media_mb`

**Default:** `50`

The largest remote image or video copied into Matrix, in megabytes. Anything bigger is linked instead. Keep it at or below your homeserver's upload limit (`max_upload_size` in Synapse).

### Notifications

#### `atproto.notification_poll_seconds`

**Default:** `30`

How often each account's notifications (new followers, likes, reposts, replies, mentions, quotes) are checked. `0` turns notifications off.

This is the longest a notification can take, not the usual wait. When the live feed delivers a like, repost, reply, quote or mention aimed at a local account, that account is checked within a second or two instead of at the next round. The live feed only carries accounts someone here follows, so this setting is what decides how quickly interactions from everyone else show up. Lowering it (to `10`, say) costs one small request per account per interval.

### Chat

#### `atproto.chat_poll_seconds`

**Default:** `10`

How often each account's chats are checked for new messages. `0` turns chat off entirely.

#### `atproto.chat_allow_incoming`

**Default:** `following`. One of `all`, `following`, `none`.

Who may start a chat with a local account: anyone, only accounts it follows (Bluesky's own default), or nobody. Published as each account's chat declaration.

## `encrypted_media`

An image or video forwarded out of an end-to-end encrypted room often keeps its file encrypted. Publishing it takes a decrypted copy on the homeserver, which the sender is asked to confirm (reply "confirm", or react 👍 in any skin tone). React 🔓 instead and you are never asked again (the [`auto_decrypt_media`](COMMANDS.md#set) preference). Several bridges on one server can share that prompt and that copy, so the sender is asked once and the file is decrypted once.

#### `encrypted_media.bridges`

**Default:** `[]` (this bridge works alone)

The bot MXIDs of the bridges that share decrypted copies, in the order they ask. Include this bridge's own bot. The first bridge in the list that wants to publish the post asks; each later one waits [`wait_seconds`](#encrypted_mediawait_seconds) per place in the list, then asks only if no bridge before it has asked or announced a copy. The bridge that asked decrypts the file, uploads it once, and announces it to the others with a `software.haven.decrypted_media` event related to the post (a type clients don't show). The others check the copy is exactly the sender's file (re-encrypting it with the key in the message must give the encrypted file's hash) before using it, so no bridge has to trust another.

The same list and turns are used to share a video converted to MP4 (see [`bridge.video_conversion_max_mb`](#bridgevideo_conversion_max_mb)).

Give every bridge the same list, e.g. `["@fediverse:example.org", "@bluesky:example.org", "@nostr:example.org"]`.

#### `encrypted_media.wait_seconds`

**Default:** `5`

How long each bridge waits, per place in [`bridges`](#encrypted_mediabridges), for the ones before it to ask first.

## Changing settings from the widget

The widget's Admin, Settings page lists every setting with its current value and a description. Bridge admins (see [`bridge.admins`](#bridgeadmins)) can change the ones marked editable there; a change is stored in the bridge's database (the `bridge_state` table, keys starting `setting:`), takes precedence over `config.yaml`, and applies straight away. "Reset to config.yaml value" removes the stored change.

Not editable there, only in `config.yaml`: secrets (tokens, passwords, the Postgres DSN, whose values are never shown), deployment settings (`bridge.domain`, `public_base_url`, listen address, `internal_base_url`, `synapse.*`, `appservice.registration_path`, `id`, `user_prefix`, `bot_localpart`, `storage.*`, the PLC directory, AppView and chat service addresses), settings read only at startup (`atproto.jetstream_urls`, `logging.level`), and privilege settings (`bridge.admins`, `bridge.allow_db_setting_overrides`, `synapse.admin_token`).

Changing the room access settings or `set_msc4501_profile_room` updates every existing room in the background, as a restart would. The two invite levels are the exception: an existing room the bridge made follows them the next time someone joins or leaves it. Turning on `backstage_space_enabled` adds the additional domains' bots to the backstage space. Changing `chat_poll_seconds` or `chat_allow_incoming` republishes every account's chat declaration. The bot's name and avatar, the handle rules and the relays are applied right away.
