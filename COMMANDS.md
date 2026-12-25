# Bot commands

The bridge is controlled from inside Matrix by either tagging/mentioning the bot followed by the command (e.g. `@bluesky:example.org create profile`), or starting a message with `]<command>` (e.g. `]follow alice.bsky.social`). A few general rules apply to all of them:

- A command is only recognized on the **first line** of a message. If the message is a reply, the quoted fallback some clients prepend is skipped first.
- Keyword matching is case-insensitive.
- The `]` prefix only counts when a real command word follows it immediately (`]help`, not `] help`). A message that merely starts with `]` is an ordinary message (and, in your Profile Room, an ordinary post).
- `]` followed by a space is an **aside**: `] just chatting` is said in the room but never published, as a post or as a reply, and the bot doesn't answer it (not even `] ` alone). The same goes for the other bots' prefixes in `appservice.other_command_prefixes`. See [Chatting in your Profile Room](FEATURES.md#chatting-in-your-profile-room).
- Every command **except `]help`** only works for users on the bridge's own homeserver, and for users of other homeservers a bridge admin has let in (see [`]allow`](#allow-mxidhomeserver-value)). Anyone on any server can invite the bot to a room, and this stops them minting identities under your domain. `]delete profile` always works for whoever has an identity, even once their access is taken away.
- The bridge's own bot and ghost accounts never trigger commands, so a mirrored post that happens to start with `]` is never misread as one.
- Tagging the bot with no recognized command shows the `]help` section overview (if nothing else was said) or a short pointer to `]help` (if something else was said that wasn't recognized).
- A message addressed to the bot is never published as a post, even if the command in it was mistyped.
- The prefix is configurable (`appservice.command_prefix`). `]` is the default, chosen not to clash with matrix-appservice-activitypub's `;`, so both bots can sit in the same room.

Most of these are also buttons in the bridge's room widget ([`]widget`](#widget)). See [Widget vs. commands](#widget-vs-commands).

Everything that happens without a command (posting, liking, replying, what shows up in which room) is described in [FEATURES.md](FEATURES.md).

## Contents

- [Profile](#profile)
  - [`]create profile`](#create-profile-handle)
  - [`]id`](#id-numberhandle)
  - [`]status`](#status)
  - [`]posters`](#posters-addremove-userexampleorg)
  - [`]set`](#set)
  - [`]import follows`](#import-follows-handleexamplecom)
  - [`]banner`](#banner-mxcservermediaid)
  - [`]sync profile`](#sync-profile-onoff)
- [General](#general)
  - [`]help` / `]help <section>`](#help--help-section)
  - [`]follow`](#follow-handleexamplecom)
  - [`]unfollow`](#unfollow-handleexamplecom)
  - [`]following`](#following)
  - [`]chat` / `]dm`](#chat-handleexamplecom--dm-handleexamplecom)
  - [`]import <url>`](#import-url)
  - [`]repost`](#repost-reply-to-a-post)
  - [`]republish`](#republish-reply-to-your-post)
- [Advanced/Maintenance](#advancedmaintenance)
  - [`]block`](#block-handleexamplecom)
  - [`]unblock`](#unblock-handleexamplecom)
  - [`]backfill`](#backfill-n)
  - [`]widget`](#widget)
- [Admin](#admin)
  - [`]allow`](#allow-mxidhomeserver-value)
  - [`]disallow`](#disallow-mxidhomeserver-value)
  - [`]allowed`](#allowed)
  - [`]refresh`](#refresh-handleexamplecom)
  - [`]unpublish`](#unpublish-post-link)
- [Danger Zone](#danger-zone)
  - [`]link profile`](#link-profile)
  - [`]unlink profile`](#unlink-profile)
  - [`]replace room`](#replace-room)
  - [`]replace dm` / `]replace chat`](#replace-dmchat-handleexamplecom)
  - [`]delete profile`](#delete-profile)
- [Widget vs. commands](#widget-vs-commands)

---

## Profile

Setting up and maintaining your own Bluesky identity.

### `]create profile [handle]`

**Syntax:** `]create profile`, or `]create profile <handle>` for one more identity (`]create profile work`, or the whole handle, `]create profile work.example.org`).

**What it does:** One-shot setup. Claims the handle `<your username>.<bridge domain>`, creates your ATProto account and registers its DID with the public PLC directory, creates a new Matrix room (bot as creator/admin), invites you and sets your power level to 99 (one below the bot), copies your current Matrix display name and avatar onto the room, marks it as an MSC4501 profile room owned by you, and publishes your profile. It also gives you a notifications room and a personal space holding all of your bridge rooms (see [Your rooms](#your-rooms)). When you join the Profile Room, the bot posts a welcome message explaining how it works.

With a handle, it does the same for a further identity of yours with that handle: its own account, DID and Profile Room. You may have up to `bridge.max_identities_per_user` identities (5 by default); bridge admins any number. A new identity doesn't become your active one (see [`]id`](#id-numberhandle)).

**Who can run it:** Any local Matrix user, and users of other homeservers with a grant. Run again for an identity you already have (bare, the one with your default handle), this doesn't create another: it makes sure your space and notifications room exist and re-invites you to any of your rooms you're not in (a harmless no-op if nothing is missing).

**Notes:** Characters in your username that a hostname can't hold become hyphens (`john_smith` becomes `john-smith`). The handle is refused if it is reserved (a name on the built-in list is still yours if it is your own Matrix username), already taken by another user, another Matrix user's username on that domain's homeserver (`alice.example.org` is kept for `@alice:example.org`), or is a subdomain another service on the site answers for; the reply says which. A handle you choose can't have two hyphens in a row. A bridge admin may also take their domain itself as a handle (`]create profile example.org`) unless `handles.domain_handles` is `off`; nobody else may (see [CONFIG.md](CONFIG.md#handlesdomain_handles)). Registering a DID is public and permanent.

Whose handles are on which domain: users of a homeserver one of `bridge.additional_domains` is for get theirs on that domain (`alice.example.com`). Users of other homeservers get theirs on the bridge's domain with their homeserver after their name, `alice--matrix-org.example.org` (and `work--matrix-org.example.org` for `]create profile work`), so they can never take a local user's name. A two-letter username can't make such a handle (DNS keeps `ab--` for other uses); choose a longer one with `]create profile <handle>`.

---

### `]id [number|handle]`

**Syntax:** `]id` or `]id list` to list your identities; `]id <number>` or `]id <handle>` to switch.

**What it does:** Lists your Bluesky identities, numbered, marking the active one. The active identity is the one that acts for you anywhere except inside one of your Profile Rooms: following, chats, reactions and replies in other rooms, and the widget. Inside a Profile Room, that room's own identity acts (so `]status`, `]follow` or `]delete profile` there are about it). Until you choose, your first identity is the active one. `]id 2` or `]id work` makes that one active.

**Who can run it:** Anyone with an identity.

---

### `]status`

**Syntax:** `]status`, no argument.

**What it does:** Shows your handle, DID, Profile Room and bsky.app profile link: your active identity's, or inside one of your Profile Rooms, that room's.

**Who can run it:** Any local user with an identity.

---

### `]posters [add|remove @user:example.org]`

**Syntax:** Inside a Profile Room: `]posters` or `]posters list` to list; `]posters add @user:example.org` to allow one; `]posters remove @user:example.org` to remove one.

**What it does:** Manages who besides its owner may post as the room's Bluesky identity from that room. An allowed poster's messages there are handled exactly as the owner's: posts, replies, quotes, `]repost` and media all go out as the room's identity, never as an identity of their own. Their reactions are their own: a like or a 🔁 repost goes out as their own identity (or asks them to make one), so the room's identity never likes or reposts something just because a poster reacted. They may edit, `]republish` or delete only what was made from their own messages; the owner may delete anything. Outside the room nothing changes for them. Adding someone invites them to the room if they aren't in it, and their knock on it is let in.

**Who can run it:** Anyone in the room may list. Only the identity's owner or a bridge admin may add or remove. Posters may be on any homeserver, with or without access to the bridge of their own. The owner can't be added, nor a bot or bridged account.

**Notes:** Removing someone takes effect at once; what they already published stays. If the owner's own access is taken away (see [`]disallow`](#disallow-mxidhomeserver-value)), their posters are parked with them. Deleting the identity drops its list.

---

### `]set`

**Syntax:** `]set` or `]set list` (every setting and its value), `]set <setting>` (one, explained), `]set <setting> on|off`, `]set <setting> default`.

**What it does:** Your own preferences, as matrix-appservice-activitypub's `;set`. Current settings:

- `notification_mentions` (default on): whether the bot's notifications of someone's follow, like, repost, reply, mention or quote tag you, so they show in your client's Notifications panel (Element's bell) and highlight like a mention. A notifications room set to "Mentions & keywords" then pings for each; a muted room stays muted. Off, they're plain messages and the room's own notification setting alone decides. Command replies are never tagged.
- `notify_follows`, `notify_likes`, `notify_reposts`, `notify_quotes`, `notify_replies`, `notify_mentions` (default on): which of the bot's notifications you get: new followers, likes, reposts, quotes, replies and mentions. Off, that kind isn't sent at all. (A reply or quote is still mirrored into Matrix either way.)
- `auto_decrypt_media` (default off): encrypted files you forward out of an end-to-end encrypted room are sent without asking you first, the decrypted copy being made in the background (a failure is still said). Reacting with 🔓 to the bot's question turns it on, here and in the other bridges listed in `encrypted_media.bridges`; `set` and the widget change only this bridge's, so turn it off in each. The widget's Settings > General tab has a toggle for it.

The widget's Settings > Notifications tab has a toggle for each of the notification ones.

**Who can run it:** Anyone on this homeserver, from any room the bot is in. Settings belong to your Matrix account.

**Notes:** Only a setting you've changed from its default is stored.

---

### `]import follows [handle.example.com]`

**Syntax:** `]import follows handle.example.com` (or `]import following`), naming any Bluesky account: a leading `@`, a DID or a `bsky.app/profile/...` link also work. Or upload a file and send `]import follows` with no argument as a reply to it (a plain or thread reply both work).

**What it does:** Follows every account on the list, one after another, exactly as `]follow` would: with a handle, everyone that account follows (read from its own repository, so it works for any account, such as the one you're moving here from); with a file, every account it lists. The file is plain text with one handle, DID or `bsky.app` profile link per line. A CSV works too: only its first column is read, and a header row is skipped. Accounts you already follow, and your own, are skipped. When it's done the bot posts one summary: how many were followed and skipped, and each failure with its reason.

**Who can run it:** Requires an identity.

**Notes:** Runs in the background and can take minutes, since each newly followed account gets its own room and its recent posts. Bluesky has no follows export of its own, which is why a handle is the main way in. matrix-appservice-activitypub's version takes a fediverse export file instead. The widget accepts the file directly, without needing it to be an upload you reply to. Following accounts hosted on this bridge isn't supported yet, so they are listed as failures.

---

### `]banner mxc://server/mediaid`

**Syntax:** `]banner mxc://server/mediaid`; or reply to an image message with just `]banner`; or `]banner remove`.

**What it does:** Sets your profile's banner image. Matrix has no stable room-banner state yet, so it is recorded in your Profile Room as MSC4221's banner state (under that proposal's unstable name) and published from there. Any client that sets that state itself has the same effect.

**Who can run it:** Requires an identity. Works from any room the bot is in; it always applies to your own profile.

**Notes:** The image is re-encoded if it is over 1 MB or carries metadata (see [FEATURES.md](FEATURES.md#what-happens-without-a-command)).

---

### `]sync profile [on|off]`

**Syntax:** `]sync profile` to see whether it is on; `]sync profile on` or `]sync profile off`.

**What it does:** Profile sync makes the Profile Room's name, avatar and banner follow its owner's global Matrix profile: display name, avatar and banner (the MSC4133 profile field `chat.commet.profile_banner`). Turning it on applies the global profile at once; after that a change is picked up when the owner's name or avatar changes in the room (a per-room nickname alone changes nothing) and by a check every `bridge.profile_sync_interval_minutes`, which also catches banner changes. A removed global avatar or banner removes the room's. The bio (the room's topic) is never synced. Turning it off leaves the room as it is. The widget's Create Profile turns it on with its "Sync name, avatar and banner" box.

**Who can run it:** Inside a Profile Room, its owner or a bridge admin.

**Notes:** The bot only sets what the owner could set in the room themselves, and says what it can't set for lack of power. In a Profile Room shared with matrix-appservice-activitypub and matrix-appservice-nostr, each bridge with sync on waits its own few seconds (0, 15 and 30, this bridge 15) and sends only what still differs, so one change is applied once. See [Profile sync](FEATURES.md#profile-sync).

---

## General

Following, chat and everyday commands.

### `]help` / `]help <section>`

**Syntax:** `]help`, or tag the bot with nothing else, shows a table of every section (Profile, General, Advanced/Maintenance, Admin, Danger Zone) with a one-line blurb each. `]help <section>` (e.g. `]help profile`, `]help advanced`) shows that section's commands. `]help all` shows every section's commands in one table.

**What it does:** Sends a table as a rich `m.text` message (not a notice, so "hide notices" client settings don't suppress it).

**Who can run it:** Anyone, including users on other Matrix homeservers. This is the one exception to the local-users-only rule.

**Notes:** Read-only. An unrecognized section name falls back to the section overview.

It lists only what you can use. Only bridge admins see the Admin section. A user of another homeserver sees only the commands they may run: with a grant and third-party access on, the same as a local user; otherwise just `]help`, `]posters`, `]delete profile`, and `]repost`/`]republish` in a room they may post from. With a `matrix-only` grant, just `]help`, and `]delete profile` while they have an identity left from an earlier grant. A section with nothing left in it is left out, and asking for one you can't see gets the overview, as for an unknown section.

---

### `]follow handle.example.com`

**Syntax:** `]follow handle.example.com`. A leading `@`, a DID, or a `bsky.app/profile/...` link also work. With no argument inside an account's Remote User Room, follows that account.

**What it does:** Follows the account as you: publishes a follow in your repository, creates or reuses the account's Remote User Room (with a ghost user carrying its name and avatar), and invites you into it. The first time anyone here follows an account, its most recent posts are mirrored in (`atproto.follow_backfill_count`, default 15). New posts then arrive live.

**Who can run it:** Requires an identity first.

**Notes:** No-op with a notice if you already follow them. A handle only counts if the account it points at claims that handle back. Following an account hosted on this same bridge isn't supported yet.

---

### `]unfollow handle.example.com`

**Syntax:** `]unfollow handle.example.com`, or no argument inside that account's room.

**What it does:** Deletes your follow and removes you from the room.

**Who can run it:** Requires an identity.

**Notes:** Leaving (or being removed from) a Remote User Room does the same thing, so nobody stays following an account (and has its posts collected) without being in the room they arrive in. A leave the bridge missed, say while it was down, is caught the next time it starts. The room itself stays for anyone else here who follows the account.

---

### `]following`

**Syntax:** `]following`, no argument.

**What it does:** Lists the accounts you follow and their rooms.

---

### `]chat handle.example.com` / `]dm handle.example.com`

**Syntax:** `]chat handle.example.com` or `]dm handle.example.com` (the same command: Bluesky has one kind of direct message, which it calls Chat). With no argument inside an account's Remote User Room, chats with that account.

**What it does:** Starts, or reuses (re-inviting you if you'd left), a room for your Bluesky chat with that account, named "<handle> (Chat)". It is an ordinary room by default; the host can have chat rooms created as Matrix direct messages instead (`bridge.chat_rooms_as_dms`, see [CONFIG.md](CONFIG.md#bridgechat_rooms_as_dms)). Messages you send there are delivered as chat messages; the other person's replies appear from their ghost user.

**Who can run it:** Requires an identity. Refuses if the handle belongs to a user of this bridge; just start an ordinary Matrix DM with them.

**Notes:**
- A chat someone on Bluesky starts with you creates its room and invites you automatically. Who may start one is set by the host (`atproto.chat_allow_incoming`; Bluesky's own default is only accounts you follow), and the other side has the same kind of setting: if they don't accept chats from you, the reply says so.
- Inviting a ghost user directly into a new DM also starts a chat with that account.
- Chat messages are text only. A file you send is delivered as a link to it. A message longer than 1000 characters is split into several.
- Emoji reactions carry over both ways: react to a chat message and the other person sees it, and theirs appear from their ghost. Removing one removes it on the other side.
- A reply is a reply on both sides: replying to a message in the room sends a Bluesky reply to it, and a reply made on Bluesky shows as a Matrix reply.
- Redacting a message you sent deletes it for you on Bluesky; the chat service doesn't let you delete it for the other person. A message they delete is redacted here.
- Chat doesn't go through your repository; it lives on Bluesky's chat service, which the bridge talks to on your behalf. New messages are checked every `atproto.chat_poll_seconds` (default 10).
- The bridge has no end-to-end encryption support. If your homeserver forces encryption on new private rooms, you'll be told the chat room can't work until a server admin changes that; see [`]replace chat`](#replace-dmchat-handleexamplecom) for replacing such a room afterwards.

---

### `]import <url>`

**Syntax:** `]import https://bsky.app/profile/<handle>/post/<id>` (an `at://` post address also works).

**What it does:** Mirrors that one post into its author's Remote User Room, creating the room if needed, and invites you to it, without following the author.

**Who can run it:** Anyone with a Profile Room. The widget's Import button follows the same rule.

---

### `]repost` (reply to a post)

**Syntax:** Send `]repost` as a reply to a post to repost it. Add text after it (`]repost Worth reading`) to quote-post it with that text instead. Reacting to a post with 🔁 is the same as a bare `]repost`.

**What it does:** Reposts (or quotes) that post from your account, and leaves a card in your own Profile Room: "🔁 *you* reposted *author*'s post" with a preview and a link to the post. The repost may have happened in someone else's room, and your Profile Room is your timeline. The bot sends the card, with an MSC4144 per-message profile so that clients which support it show it as yours.

**Who can run it:** Requires an identity. "A post" is any message that stands for one: a mirrored Bluesky post in any room (including a mirrored repost, which acts on the original), or a local user's own post.

**Notes:** Undo it by removing the 🔁 reaction, redacting the command message, or redacting the card; any of the three works, and the other is cleaned up. Reposting something twice does nothing the second time.

### `]republish` (reply to your post)

**Syntax:** Send `]republish` as a reply to one of your posts.

**What it does:** Publishes the post again, as a new post, as the message now reads. Bluesky's app ignores edits to a post, so this is how an edit shows. The bridge does it by itself when you edit a post nobody has interacted with; when someone has, it tells you to use this.

**Who can run it:** Requires an identity, and the post must be yours.

**Notes:** The old post's likes, reposts, replies and quotes are lost: they belong to the old post. The new post keeps the original date, still answers what it answered, and stays pinned if it was.

---

## Advanced/Maintenance

Blocking, refilling rooms, and other things almost nobody needs day to day.

### `]block handle.example.com`

**Syntax:** `]block handle.example.com`, or no argument inside that account's room.

**What it does:** Publishes a block of the account from yours and unfollows it. On ATProto a block is a public record that Bluesky enforces in both directions.

**Who can run it:** Requires an identity.

---

### `]unblock handle.example.com`

**Syntax:** `]unblock handle.example.com`, or no argument inside that account's room.

**What it does:** Removes your block. It does not re-follow.

---

### `]backfill [N]`

**Syntax:** `]backfill` (uses the configured default count, `atproto.follow_backfill_count`) or `]backfill N`. Run inside a Remote User Room: at the room root to backfill that account's own posts, or as a reply to a mirrored post (or inside its thread) to backfill that conversation's replies instead.

**What it does:** Pulls up to N posts (or that post's replies) through the same mirroring path a live delivery uses, so a backfilled post is indistinguishable from a live one and already-mirrored posts are never duplicated. Replies are placed in a Matrix thread under the post, each sent by its own author's ghost. Runs in the background, with a summary posted once done.

**Who can run it:** Any local user, with the default count. Only a server admin (`bridge.admins`, or a Synapse server admin if `synapse.admin_token` is set) can specify a custom N, since an arbitrarily large one means unbounded fetches against someone else's server.

**Notes:** A brand-new follow already triggers one automatic backfill. This is for topping that up or pulling in a specific conversation. A reply written by a user of this bridge isn't pulled into the thread; it already lives in their own Profile Room.

---

### `]widget`

**Syntax:** `]widget`, run in whatever room should get it.

**What it does:** Adds the bridge's room widget: buttons for most of the commands here, the same in whatever room it's in. See [Widget vs. commands](#widget-vs-commands).

**Who can run it:** Any local user, in any room the bot is in and may change the settings of.

**Notes:** Your Profile Room and notifications room get the widget by itself, and if they were made before the widget existed, they get it once, the next time the bridge starts. No other room gets it unless you run this. A room's members can remove it, and it isn't put back. Running `]widget` adds a fresh one each time, so running it again adds a second rather than doing nothing; remove a stale one in your client's widgets panel.

---

## Admin

Bridge-wide maintenance and who may use the bridge, gated to a server admin.

### `]allow mxid|homeserver <value>`

**Syntax:** `]allow mxid @user:example.net` or `]allow homeserver example.net`, optionally followed by a tier, `full` (the default) or `matrix-only`, and by `domain example.com`. For example `]allow mxid @user:example.net matrix-only domain example.com`.

**What it does:** Lets users of another homeserver use the bridge: one user, or everyone on a homeserver. A homeserver grant first posts a warning (it lets in every account on a server you don't control) and is only made once you reply "confirm" to it. A grant to one user takes effect at once. Once a grant is made, knocks its users made on Remote User Rooms before it are let in too (checked in the background; a follow-up message says how many). The tier says how much they get:

- `full`: everything a local user can do, identities included.
- `matrix-only`: into the bridge's rooms only. Their knocks on Remote User Rooms are accepted as a full user's are (by the room's ghost, or by the bot of the additional domain their grant names), but they never get a Bluesky identity or handle and nothing they do is bridged: their messages, replies, reactions, edits and redactions stay on Matrix, even in a Profile Room whose owner made them an allowed poster (`]posters`). Every command but `]help` refuses them with "Your access to this bridge is Matrix-only: you can join its rooms, but nothing you do is bridged.", and `]help` lists only `]help`. They get no welcome, space or notifications room, and only the read-only widget of users of other homeservers (`bridge.widget_other_homeservers`). A user moved to `matrix-only` from `full` keeps their identities, parked (nothing goes out), and may still run `]delete profile`; redacting one of their posts that went out earlier still deletes it on Bluesky.

With `domain <domain>` (the bridge's `bridge.domain` or one of its `bridge.additional_domains`; any other is refused), the granted users' new identities get handles on that domain. Wherever they are, their handles keep their homeserver after their name (`@alice:example.net` gets `alice--example-net.example.com` on `example.com`), so they never take a name of that domain's own users. A user's own grant names the domain first, else their homeserver's grant, else it is `bridge.domain`. Users of a homeserver an additional domain is for always stay on that domain. Running `]allow` again for the same user or homeserver without `domain` keeps the domain already named; with one, it changes it. Identities that already exist never move.

**Who can run it:** Bridge admins (`bridge.admins`, or a Synapse server admin if `synapse.admin_token` is set).

**Notes:** Nothing happens while `bridge.third_party_access` is off, whatever the grants. A homeserver grant for the bridge's own homeserver (`synapse.server_name`, or an additional domain's `same_homeserver` name) is refused: its users are local and need none. A user's own grant or ban wins over their homeserver's, whatever the tiers: a user's own `matrix-only` grant holds them to it under a `full` homeserver grant, and a user's own `full` grant lifts them above a `matrix-only` one. From most to least access: `full`, `matrix-only`, no grant, banned. The Nostr and ActivityPub bridges also have a "shadow" tier and room grants, for identities made automatically when someone replies or reacts; this bridge never makes an identity nobody asked for, so it has neither.

---

### `]disallow mxid|homeserver <value>`

**Syntax:** `]disallow mxid @user:example.net` or `]disallow homeserver example.net`.

**What it does:** For a homeserver, removes its grant. For one user, bans them: the ban outranks their homeserver's grant, and `]allow mxid` lifts it. A ban drops any domain their own grant named. Immediate. Nothing they already have is deleted: their identities stay, parked (nothing they post, reply or react goes out, and they can't run commands), until access is granted again or they run `]delete profile`, which always works.

**Who can run it:** Bridge admins.

---

### `]allowed`

**Syntax:** `]allowed`, no argument.

**What it does:** Lists every grant and ban, who made it, the domain a grant names (if any), and whether `bridge.third_party_access` is on.

**Who can run it:** Bridge admins.

---

### `]refresh [handle.example.com]`

**Syntax:** `]refresh` inside a Remote User Room, or `]refresh handle.example.com` anywhere.

**What it does:** Re-reads the account's identity and profile and brings everything the bridge keeps in sync with it up to date now, rather than waiting for the live feed to report a change:

- The ghost's handle, display name and avatar.
- The room's name, avatar, topic (bio) and banner.
- The room's MSC4501 owner (`org.matrix.msc4501.social.profile_user_id`).
- The ghost's MSC4501 profile room field, brought into line with `bridge.set_msc4501_profile_room` either way: set if the setting wants it, removed if it no longer does.
- With `bridge.msc4607_profile_connections`, the ghost's profile connections and the room's `software.haven.verified_connection` state.
- The room's join rule and history visibility, brought into line with `bridge.ghost_room_join_rule` and `bridge.world_readable_remote_rooms`.

**Who can run it:** Server admins only (`bridge.admins`, or a Synapse server admin if `synapse.admin_token` is set), as in matrix-appservice-activitypub.

**Notes:** Best-effort per piece: one part failing doesn't stop the rest. A ghost's Matrix ID is derived from the account's DID, not its handle, so it never changes when the handle does. Every Remote User Room is also brought into line with the settings each time the bridge starts.

---

### `]unpublish <post link>`

**Syntax:** `]unpublish https://bsky.app/profile/<handle>/post/<id>` (an `at://` post URI works too).

**What it does:** Makes Bluesky drop a post by an account on this server that is already gone from it but still shows in apps. The bridge writes an empty placeholder at the post's address and deletes it straight away, so relays get an ordinary delete. Apps already hold the post, so they shouldn't show the placeholder.

**Who can run it:** Server admins only, as for `]refresh`.

**Notes:** Only for a post that is already gone from this server. That happens when the post was deleted while nothing was listening on the firehose, such as by a script run with the bridge stopped: relays were then told only that the repository changed. A post still here is deleted by deleting its Matrix message, which removes it everywhere.

---

## Danger Zone

The commands below directly manipulate the binding between a Matrix room and a Bluesky identity: which room an identity lives in, or whether it exists at all. Used on the wrong room, or without understanding what they do, they can leave things in an inconsistent state, and one of them is irreversible. Every command here is confirmation-gated for that reason: running it only checks that it would be allowed and posts a warning explaining exactly what will happen. Nothing changes until you **reply "confirm" to that specific warning message**.

- Only the person who ran the command can confirm it.
- The "confirm" must be a reply to the warning. A bare "confirm" is just an ordinary message (and, in your Profile Room, an ordinary post).
- Everything is checked again when you confirm, so a stale warning can't do something that's no longer allowed.

---

### `]link profile`

**Syntax:** `]link profile`, then reply "confirm" to the warning. Run inside the room you want to bind your identity to.

**What it does:**
1. `]link profile` alone checks that you may link this room (you don't already have a Profile Room, the room isn't already used by the bridge for something else, it isn't encrypted, and you have enough power in it to change its name), then warns that this makes the room your permanent Bluesky profile.
2. Replying "confirm" binds your identity to the room, creating and registering an identity if you don't have one, or reattaching a previously unlinked one. The room's name, topic and avatar become your display name, bio and avatar.

**Who can run it:** Any local user whose active identity has no Profile Room (or who has no identity yet), in a room they control that the bridge isn't already using. With several identities, switch to the one to link first with `]id`.

**Notes:** Unlike [`]create profile`](#create-profile-handle), this doesn't make a room for you: you need to already control one and have invited the bot. A room's type can't be changed after creation, so a linked room doesn't carry the MSC4501 profile room type; everything else is set up the same.

---

### `]unlink profile`

**Syntax:** `]unlink profile`, then reply "confirm" to the warning.

**What it does:**
1. `]unlink profile` alone warns that the room stops publishing for you immediately and becomes linkable as a different identity by anyone with enough power there.
2. Replying "confirm" detaches your Profile Room from your identity. Nothing is told to Bluesky and nothing is deleted: your handle, DID, existing posts, follows and followers are all preserved. This is how you move your profile: unlink, then `]link profile` or `]create profile` to attach the same identity to another room.

**Who can run it:** Any local user with a Profile Room. Run inside a Profile Room, it is about that room's identity; anywhere else, about your active one.

**Notes:** Posts you already made stay published and are still rebuilt from the old room's messages, so don't remove the bot from it. Contrast with `]delete profile`, which erases the identity itself.

---

### `]replace room`

**Syntax:** `]replace room`, then reply "confirm" to the warning. Run inside the room to be replaced.

**What it does:**
1. `]replace room` alone works out what kind of room this is and whether you may replace it, then warns, naming that kind.
2. Replying "confirm" creates a new room for the same purpose (your Profile Room, a Remote User Room, a Chat room, or your notifications room), set up the way the bridge sets rooms up now, with a `predecessor` link to the old one. The old room is tombstoned and renamed with a "(Replaced MM/DD/YYYY)" suffix. For a Profile Room or Remote User Room, the other local members are invited to the new room too. Nothing changes on Bluesky.

**Who can run it:**
- Your own Profile Room: you, or a server admin.
- A Remote User Room: a server admin only.
- A Chat room or notifications room: its owner, or a server admin.
- A notifications room shared by several people (one person's accounts on two homeservers, say, each pointed at the same room by a server admin): never, since the others would be left behind.

**Notes:** Nobody is removed from the retired room. Refuses outright if the room turns out to be registered as more than one kind of room at once; that means something is already wrong and this isn't the way to fix it. Also refuses for a Profile Room shared with other bridges (it carries another bridge's `m.bridge` state, or one of `appservice.other_bot_users` / `other_bridge_users` is in it): they would be left behind in the old room.

---

### `]replace dm/chat handle.example.com`

**Syntax:** `]replace chat handle.example.com` or `]replace dm handle.example.com`, then reply "confirm" to the warning. Unlike `]replace room`, run from **anywhere**.

**What it does:** The Chat-room equivalent of `]replace room`, for the case that command can't reach: a chat room the bot can't read commands in (one that ended up encrypted). It looks your chat room with that account up directly. Otherwise identical: new room for the same conversation, predecessor link, old room tombstoned.

**Who can run it:** The chat's owner.

**Notes:** Warning and result go to wherever you ran the command, never into the old room.

---

### `]delete profile`

**Syntax:** `]delete profile`, then reply "confirm" to the warning.

**What it does:**
1. `]delete profile` alone posts an itemized warning of exactly what will happen.
2. Replying "confirm" deletes the identity: tells the Bluesky network the account is deleted (so the profile and every post disappear there), permanently retires its DID, removes you from every other room the bridge put you in (followed accounts, chats, notifications) and from your space, renames your Profile Room to end in "(Deleted)", and erases the identity here: signing key, follows, and all record of its posts. The handle is freed.

**Who can run it:** Any local user with an identity, and a user of another homeserver even once their access is taken away. It always acts on whoever confirms, never on someone else. Run inside a Profile Room, it deletes that room's identity; anywhere else, your active one. If you have other identities, they keep your space and notifications room, and you stay in the rooms of accounts they follow.

**Notes:** Irreversible, and the only command here that is. The Profile Room itself is left for you to leave when you like. A Profile Room shared with other bridges is not renamed, since its name is still your display name on their networks. Running `]create profile` afterwards gives you a brand new account with a different DID; nothing carries over.

---

## Widget vs. commands

The room widget is a small web page served by the bridge (`/widget` under `bridge.public_base_url`) that widget-capable clients such as Element show in a room. It never trusts what its own address says about who you are: it asks your client for a Matrix OpenID token, which your homeserver vouches for, and it only acts in a room you choose if you are joined to it. Each button runs the same handler the command does, with the same checks, and shows its answer.

It covers `create profile` (with a handle too, from New identity, and with an existing room of yours as the Profile Room, see [Profile sync](FEATURES.md#profile-sync)), `id` (the identity at the bottom of the sidebar, and Your identities on Profile), `allow`, `disallow` and `allowed` (Admin > Access, where each listed grant or ban has Revoke or Unban, which deletes it outright rather than banning; banning is the Disallow control), `follow`, `unfollow`, `block`, `unblock`, `chat`, `import <url>`, `import follows` (from a handle, or a file handed over directly), `backfill` (including the admin-only custom count), `banner` (an image handed over directly), `link profile`, `unlink profile`, `replace room` and `delete profile`. It also shows a list of who you follow, each with an Unfollow button. Its Settings > Notifications tab has a toggle for each notification preference (`set`). Importing a post from the widget's Home page answers on the page itself rather than with a notice in the room, and so do profile edits, preference toggles and Room recovery. Its posts' Reply, Repost, Quote and Like buttons do what replying, reposting (`repost` or a 🔁) and liking in Matrix do, for posts in Matrix or not (see [FEATURES.md](FEATURES.md)).

For `link profile`, `unlink profile` and `replace room` the page asks "are you sure?" itself and then acts straight away, as matrix-appservice-activitypub's does. `delete profile` is the exception: it can never be undone, since the DID is retired for good, so the button only posts the usual warning in the room, and you confirm it there by replying "confirm".

It leaves out `repost`, which needs a specific post to reply to; `refresh`, an admin repair tool; `status`, `following` and `help`, which the page shows anyway or doesn't need. The widget acts as your active identity. A homeserver grant made in Admin > Access is confirmed the same way as the command's, by replying "confirm" to the bot's warning, which goes to your notifications room.
