# Features

How each thing is bridged. Most of it needs no commands at all; for the commands themselves see [COMMANDS.md](COMMANDS.md).

## What happens without a command

Most of the bridge needs no commands at all.

**In your own Profile Room**

- A **text message** from you is published as a post. Text longer than one post (300 characters) becomes a thread of up to 25 posts, split at word boundaries; anything longer is refused with a notice. Links are clickable: a bare address links to itself, and a Markdown link (`[label](https://…)`, which is how Matrix clients send a link) shows just its label, linking to the address, as does text your client's formatted message links somewhere. A thread is split outside links where possible.
- An **image** is published as a native image. It is re-encoded as JPEG if it is larger than 1 MB, in a format Bluesky doesn't accept, or carries metadata (photo EXIF data often includes GPS coordinates).
- An **animated image** (GIF, animated WebP or PNG) is published as a short video that Bluesky plays like a GIF (looping, no controls), since Bluesky shows images only as stills. Its own app does the same with an uploaded GIF. This needs `ffmpeg` installed; without it, or if the conversion fails, the image is published as it is (a still on Bluesky). Animations longer than a minute are cut off, and larger than 1080 pixels scaled down.
- An **MP4 video** is published as a native video.
- **Any other file** (documents, audio, other video formats) is published as a link card pointing at the file, served by the bridge.
- A caption on any of these becomes the post's text.
- An **encrypted** image, video or file (one forwarded out of an end-to-end encrypted room often keeps its file encrypted) needs a decrypted copy first. You're asked once, in a thread on the message: reply "confirm", or react with 👍 (any skin tone), and one plaintext copy is uploaded to your homeserver and the post goes out. React 🔓 instead and you are never asked again (the [`auto_decrypt_media`](COMMANDS.md#set) preference). Bridges listed in [`encrypted_media.bridges`](CONFIG.md#encrypted_media) (matrix-appservice-activitypub and -nostr, say) share that one prompt and that one copy: whichever comes first in the list asks, and the others use its copy once they've checked it is exactly your file. The same file forwarded again isn't asked about twice. The same goes for a file sent in a Bluesky chat.
- A **link to a Bluesky post** (`bsky.app/profile/.../post/...`) makes it a quote of that post, as pasting one into the Bluesky app does. If the link comes last it is dropped from the text, so a message that is only the link is a bare quote. The first link to a post that can be found is quoted; one that can't stays an ordinary link. A captioned image or video becomes a quote with that media.
- **Redacting** a message deletes everything published from it.
- **Editing** a message updates the post. Bluesky's app shows a post as it was first published and ignores later changes, so the post is published again as a new post (same date, still answering what it answered, still pinned if it was). That loses the old post's likes, reposts, replies and quotes, so it is only done when it has none; otherwise the post is changed in place (which other apps may show) and the room is told that `]republish`, as a reply to the post, forces it. An edit that turns a post into a thread, or a thread into a single post, is always published anew.
- Changing the room's **name, topic or avatar** changes your display name, bio and avatar.
- **Pinning** one of your posts in the room pins it on your profile, as in matrix-appservice-activitypub. Bluesky pins one post, so it is the one pinned most recently; pins of anything that isn't one of your posts are passed over. A post made into a thread pins its first post. Unpinning it, or redacting it, falls back to the next pinned post, or to none.
- Replies to your posts from Bluesky appear as a thread under the post, each from its author's ghost user, and you can answer in the thread.
- Messages from anyone else in the room (unless they reply to a post, which publishes a reply from *their* account) are not published, except from those you allow to post as your identity there ([`]posters`](COMMANDS.md#posters-addremove-userexampleorg)).
- <a id="chatting-in-your-profile-room"></a>**Chatting in your Profile Room** with someone you've invited doesn't post anything when you either:
  - **reply to something that isn't a post**, such as their message or one of your asides, as a rich reply or in a thread. A reply to one of your posts is still published as a reply;
  - **start the message with a command prefix and a space** (an aside): `] see you tomorrow`. Any of the other bots' prefixes (`appservice.other_command_prefixes`) work too, so `; ` and `[ ` keep the message off the other networks as well, if those bridges follow the same rule. The bot doesn't answer an aside, not even `] ` on its own.

**On any post, in any room**

These work on a mirrored Bluesky post and on a local user's own post alike, and act as whoever does them (so you need an identity).

- **Reacting with 👍**, in any skin tone, likes the post. Removing the reaction removes the like. Bluesky has no other reactions, so other emoji stay in Matrix.
- **Reacting with 🔁** reposts it (see [`]repost`](COMMANDS.md#repost-reply-to-a-post)).
- **Replying** to it, as a rich reply or in its thread, publishes a reply from your account. Text, images, video, files and post links work as they do in your Profile Room, and a long reply becomes a chain. Redacting the message deletes the reply.

Going the other way, a like or repost made on Bluesky of a post that is in Matrix shows as a 👍 or 🔁 reaction on the Matrix message, from that account's ghost user. For your own posts this covers everyone (you are also notified); for other posts it covers accounts followed here. A like removed on Bluesky is un-reacted here if it was by an account followed here; for anyone else the bridge is never told, so the reaction stays.

**In a Remote User Room**

- The account's posts appear as messages from its ghost user, at their original time: text with links, mentions and hashtags clickable, images and video copied into Matrix (a video with a thumbnail, its size and duration, so clients show a poster frame before playing it; this needs `ffmpeg`), link cards as links. A post is always one message: its first image or video, captioned with the text. Any further attachments are listed under "Other Attachments:" as links, since a Matrix message can hold only one file.
- A reply to a post that is in Matrix somewhere (another mirrored post, or a local user's post) is threaded under that post, in that post's room, so a conversation stays in one place. A copy headed "⤵️ Reply to *author*'s post" is also cross-posted into the replier's own room, so that room stays a complete timeline of the account.
- When a followed account replies to a post that isn't in Matrix, the conversation is brought in first, as in matrix-appservice-activitypub: its first post is imported into its author's own room (nobody is invited there) and the posts between are threaded under it. The reply is then threaded and cross-posted as above, so the copy in the replier's room is a cross-posted reply even when the reply also quotes a post.
- A reply whose conversation can't be fetched, or one met while filling in an account's history, appears in the replier's room under the same "⤵️ Reply to *author*'s post:" heading, with "post" linking to what it answers on Bluesky.
- A repost appears as one message, "🔁 reposted *author*'s post:" above the original's content, with "post" linking to the original in Matrix. If the original isn't in Matrix yet it is imported into its author's own room first (nobody is invited there). If the original is an image or video, the repost message is that same image or video with the text as its caption. Liking or replying to it acts on the original.
- A quote-post ends with "🔁 reposted *author*'s post" and a preview of the quoted post. If the quoted post has an image or video and the quote-post has no attachment of its own, the message is that image or video at preview size; if it has its own, the quoted one is shown inside the preview. Whether a quoted post that isn't in Matrix gets imported is set by `bridge.quote_import_policy`: `known` (default, only if its author already has a room here), `always`, or `never`; otherwise the line links to bsky.app.
- Posts and reposts the live feed didn't deliver are picked up by a direct check of each followed account every `atproto.catchup_minutes` (default 5).
- Deleting a post on Bluesky redacts it here.
- The account's **pinned post** is pinned in the room by its ghost, imported first if it isn't in Matrix yet. Pinning another post or unpinning on Bluesky moves or removes that pin; anything someone here pinned in the room stays pinned.
- Media larger than `atproto.max_media_mb` isn't copied into Matrix; it is linked under "Attachments:" in the post's message instead.

## Several identities

You may have more than one Bluesky identity (`]create profile <handle>`, up to `bridge.max_identities_per_user`, 5 by default; bridge admins any number), each with its own handle, DID and Profile Room. One is your **active** identity: the one that follows, chats, likes, reposts and replies for you everywhere except inside your Profile Rooms, and the one the widget acts as. Inside one of your Profile Rooms, that room's own identity acts. `]id` lists them and `]id <number|handle>` switches; until you choose, your first is active. As in matrix-appservice-activitypub and matrix-appservice-nostr. All your identities share one space and one notifications room.

**Letting others post as an identity.** In a Profile Room, [`]posters add @user:example.org`](COMMANDS.md#posters-addremove-userexampleorg) lets someone else (on any homeserver) post as that room's identity from the room: their posts, replies, quotes, reposts and likes there go out as it, and they may edit or delete only their own. `]posters` lists them and `]posters remove` stops one at once.

## Users of other homeservers

Only users of the bridge's own homeserver may use it, unless `bridge.third_party_access` is on (the default) and a bridge admin lets others in with [`]allow`](COMMANDS.md#allow-mxidhomeserver-value): one user, or everyone on a homeserver (after a confirm). They may then do everything a local user can. Their handles are on the bridge's domain with their homeserver after their name (`alice--matrix-org.example.org`), a form no local user's handle can take; users of a homeserver one of `bridge.additional_domains` is for get theirs on that domain instead (`alice.example.com`), their new identities hosted by the PDS at that domain's own address, and a grant may name the domain its users' new identities go on (`]allow ... domain example.com`). Such a domain can also have a bot of its own on that server name (`@bluesky:example.com`), which they then talk to instead of the primary one ([CONFIG.md](CONFIG.md#bridgeadditional_domains)). `]disallow` takes access away at once; their identities stay, parked (nothing they do goes out), until access comes back or they delete them, which they always may. Unlike the Nostr and ActivityPub bridges there are no "shadow" identities or room grants: this bridge never makes an identity nobody asked for.

## Your rooms

Besides your Profile Room, the bridge keeps two rooms for every user. Their names and avatars are set by the host (`bridge.space_name`, `bridge.space_avatar_mxc`, `bridge.notifications_room_name`, `bridge.notifications_room_avatar_mxc`); the defaults are "AT Proto" and "AT Proto Notifications" with the bot's avatar.

**Your space** holds every room the bridge manages for you: your Profile Room first, your notifications room second, then the room of each account you follow or imported a post from. Rooms are added when you join them and removed when you leave a followed account's room. The bot creates the space and you sit one power level below it (99), as in your Profile Room.

**Getting into a room.** Remote User Rooms and Profile Rooms are knockable by default (`bridge.ghost_room_join_rule`, `bridge.local_profile_room_join_rule`), as in matrix-appservice-activitypub. Knock on any Remote User Room and the bridge lets you in straight away: its ghost invites you. Joining doesn't follow the account; only `]follow` does that. On a Profile Room only its owner's knock is let in, so you can always get back into your own. Knocks from other homeservers are left for someone inside to answer unless `bridge.accept_federated_knocks` is on, or the knocker has been let in to use the bridge. With `bridge.world_readable_remote_rooms` on, a Remote User Room's posts and profile can be previewed without joining at all.

**Fewer membership events.** With `bridge.backstage_space_enabled` on (off by default), every ghost joins one hidden space once, and Remote User Rooms and Profile Rooms let that space's members in, so a ghost joins with one event instead of an invite plus a join. Rooms convert the first time a ghost needs in, any room the bridge can't change keeps using invites, and chat and notifications rooms are never changed. The same feature as in matrix-appservice-activitypub and matrix-appservice-nostr.

**Sharing a Profile Room with other bridges.** One room can be your profile on several networks at once: this bridge, [matrix-appservice-activitypub](https://github.com/Haven-Organization/matrix-appservice-activitypub) and matrix-appservice-nostr can all publish from the same Profile Room. Create it with any of them, invite the other bridges' bots, and run each one's link command there (`]link profile` here). The room's name, topic, avatar, banner and pins are then your profile everywhere. Each bridge has its own command prefix (`]` here, `;` and `[` by default for the others), and with the `appservice.other_*` settings ([CONFIG.md](CONFIG.md)) this bridge stays out of the others' way:
- A command for another bot (`;follow ...`, `[help`, or a message tagging their bot) is never published here, as a post or as a reply.
- The other bridges' ghosts (the fediverse or Nostr people whose likes and replies they mirror in) are never answered or obeyed: no "you need a Bluesky identity" notices, no commands.
- **Replies made through another bridge** (its widget, say) to a fediverse or Nostr post are published headed "↩ In reply to X's post", with "post" linking to the answered post, so the post makes sense on its own. The address comes from the reply's MSC4501 relation, or from the answered post if the bot can read it; without one the header is unlinked. A reply to a Bluesky post becomes a native reply instead. Editing the reply keeps the header.
- **Reposts made through another bridge** reach Bluesky too. When you repost a fediverse or Nostr post, that bridge leaves a repost card in the room, and this bridge turns it into a post of yours, laid out as the Nostr bridge's: "🔁 reposted X's post:", the reposted text with its line breaks, and `RT: ` with the link to the original as the last line, with the reposted image or (MP4) video embedded. When the card has no text of its own (a repost made from Haven), the text comes from its copy of the reposted post. The media is taken from the card, or else from the reposted post (a card made through a bridge's widget often carries it only there), one level further in if that post is itself a repost. An uncaptioned image's filename, which bridges put in place of text, is left out. A card with no media Bluesky can show embeds a link card to the original instead, showing its author. A card reposting a Bluesky post becomes a native repost instead. Undoing the repost (the other bridge redacts its card) deletes it here too. The card must come from one of `appservice.other_bot_users` acting for you (`com.beeper.per_message_profile`). The link is the card's `external_url`, or, when the card has none, the reposted post's own (the bridges set it on posts they mirror), read once if the bot can see that post. Without either, a card with media or text still goes out, unlinked; one with neither is left alone.
- `]replace room` refuses in a shared room, since the other bridges would be left behind, and `]delete profile` leaves the room's name alone. A room counts as shared when it carries another bridge's `m.bridge` state, or one of the configured bots or ghosts is in it.

**The room widget.** Your Profile Room and notifications room carry the bridge's widget (`]widget` adds it to any other room): in clients that show Matrix widgets, such as Element, a small app with the same look and layout as matrix-appservice-activitypub's (styled after Haven Desktop's Social app and Element's controls), in blue. Its sidebar drags narrower down to icons only, becomes a full-page menu on narrow screens, and has:

- **Home**: read Bluesky without leaving Matrix. A feed picker offers Following (your timeline, asked of the AppView on your behalf, so it needs a Bluesky identity here), Discover, suggested and popular feeds, and feeds you add yourself by pasting a feed's bsky.app link ("+ Add feed", kept in your browser, with a Remove button). Posts show who reposted them, what they reply to, images, videos (played in place), link cards and quoted posts, and load as you scroll. Click a post for its thread, or an author for their profile (Follow, Unfollow, Chat, Block, their posts). Every post has an Import button that brings it into Matrix and invites you to its room; once imported it reads "View on Matrix" instead. The search box finds accounts and, with a Bluesky identity, posts; pasting a post, profile or feed link opens it.
- **Profile**: your own profile as Bluesky shows it, with counts and your posts. Edit your display name and bio (your Profile Room's name and topic), avatar and banner there; changes are published right away. The Following list has Unfollow buttons and Import follows.
- **Without a profile**, Home still browses, and Profile shows what yours would look like, with a button that creates it.
- **The widget isn't tied to a room.** It is the same wherever it is opened, in a room or not: it shows the bot's answers itself, and those that come later go to the Notifications Room. What is about a room is where that room is: replacing, unlinking or deleting your Profile Room, replacing your notifications room and replacing your space (a fresh one with the same rooms) are under the "..." of their rows in Settings, General, Room recovery (where you can also make a room you choose your Profile Room); backfilling is on the account's profile page, as is, for an admin, replacing its room; and an admin has a "..." on every room in Admin, Rooms, with "Invite me" to get into it. You (and the bot) have to be in the room, and the bot answers there. A chat's room is replaced with the command in that room.
- **Users of other homeservers** can be let in to browse (`bridge.widget_other_homeservers`, off by default). Their browsers load everything from Bluesky itself. Those with a grant to use the bridge (`]allow`) get the whole widget, as a local user does.
- **An app can ship the widget with its own files**, so it loads without the bridge's server: `python -m bridge.widget_export <folder>` writes it there (with a README.txt). Its `config.json` names the bridge and the homeservers whose users use it; everyone else, or everyone if there's none, gets it without a bridge: browsing only, straight from Bluesky, nothing sent to any bridge. The bridge's own `/widget` is unchanged, and lets such copies call its API from elsewhere.
- **Settings** has two tabs. **General** (the one it opens on): Room recovery (re-invite yourself to your Profile Room, notifications room or space, and under each one's "...", replace, unlink or delete your Profile Room, make a room your Profile Room, replace your notifications room, or replace your space with a fresh one holding the same rooms), and importing follows. **Notifications**: a toggle for each kind of notification the bot sends (new followers, likes, reposts, quotes, replies, mentions) and for whether they mention you, as [`]set`](COMMANDS.md#set).
- **Admin** (bridge admins only): Identities (every local account), Rooms (every managed room, and the backstage space with a "Receive Invite" button) and Settings (every setting, editable from there unless `config.yaml` only; see [CONFIG.md](CONFIG.md#changing-settings-from-the-widget)).

Reading feeds, profiles and threads uses Bluesky's public AppView and stores nothing. The widget asks first whether it may load them straight from there (Bluesky then sees your IP address, as its media servers already do for pictures and videos), and otherwise the bridge loads them; General in Settings changes the answer later. Until there is one, nothing that depends on it is loaded. The Following feed and post search always go through the bridge, as they are asked as you. See [Widget vs. commands](COMMANDS.md#widget-vs-commands).

**Leaving a room you follow from unfollows.** A followed account's room is where its posts arrive, so leaving it (or being removed) unfollows the account, as in matrix-appservice-activitypub. Nobody can follow and then leave, keeping the bridge collecting posts no one reads. A leave the bridge missed, say while it was down, is caught when it next starts.

**Your notifications room** is a private room with the bot where it tells you about:

| Event | Message |
|---|---|
| New follower | "*name* followed you" |
| Like | "*name* liked your post", linking to your Matrix message |
| Repost | "*name* reposted your post" |
| Reply | "*name* replied to your post", with their text and a link |
| Mention | "*name* mentioned you", with their text and a link |
| Quote | "*name* quoted your post", with their text and a link |

Each names who did it with a user pill, links "your post" to your message in Matrix, and shows a short preview of the post it is about. If that post is an image or video, the notification is itself that image or video, shown small, with the text as its caption.

These are kept out of your Profile Room so that anyone else you invite there can't see who is interacting with you. They are ordinary messages that tag nobody, so whether the room notifies is entirely your own per-room setting. They are checked every `atproto.notification_poll_seconds` (default 30); when the account that did it is one somebody here follows, the notification is sent the moment the like, repost, reply, quote or mention itself arrives rather than at the next check.

## MSC4501

Rooms and events follow MSC4501 ("Rooms as Social Media Pages") the same way matrix-appservice-activitypub does, with the same settings (`bridge` section of the config):

| Setting | Default | Effect |
|---|---|---|
| (always) | | Profile Rooms and Remote User Rooms are created with the `org.matrix.msc4501.social.profile` room type and an `org.matrix.msc4501.social.profile_user_id` state event naming whose profile the room is. |
| `set_msc4501_relates_to` | on | Mirrored reposts and quote-posts, and replies cross-posted outside their thread, carry `org.matrix.msc4501.social.relates_to`. A reply inside its thread doesn't: the thread already says what it answers. |
| (with the relation) | | Any event carrying that relation also carries `org.matrix.msc4501.social.body` / `social.formatted_body`: the author's own words alone (or, for a plain repost, the reposted post's text), without the "🔁 reposted X's post" or "⤵️ Reply to" line the bridge adds for other clients. Left out when there is no text. |
| `use_msc4501_content_inline` | on | A mirrored repost says its own content is the reposted post, instead of repeating that content inside the relation. |
| `quote_import_policy` | `known` | Whether a quote-post's target is imported into Matrix when it isn't there yet. |
| `msc4144_per_message_profiles` | on | The repost/quote card the bot leaves in your Profile Room carries an MSC4144 per-message profile, so it shows as yours. |
| `use_msc4501_post_event_type` | off | Mirrored posts are sent as `org.matrix.msc4501.social.post` instead of `m.room.message`. Clients that don't know the type show nothing. |
| `set_msc4501_profile_room` | off | Each ghost's Matrix profile points at its room. Needs MSC4133 on the homeserver. |
| `msc4503_external_handle` | off | Records each ghost's real Bluesky handle: `profile`, `events` or `both`. |
| `use_msc4069_inhibit_propagation` | off | A ghost's new name and avatar reach each room in one member event (needs MSC4069 on the homeserver). |
