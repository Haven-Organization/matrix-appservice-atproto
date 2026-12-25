# Installing matrix-appservice-atproto

Setting the bridge up, natively or in Docker. Because every user's handle is its own hostname, this starts with DNS, a wildcard certificate and nginx before the bridge itself. For what the bridge does, see [README.md](README.md).

## Contents

- [Requirements](#requirements)
- [1. DNS](#1-dns)
- [2. Wildcard TLS certificate](#2-wildcard-tls-certificate)
- [3. nginx](#3-nginx)
- [4. Install and configure](#4-install-and-configure)
- [5. Register the AppService with your homeserver](#5-register-the-appservice-with-your-homeserver)
- [6. Run the bridge](#6-run-the-bridge)
- [7. Verify](#7-verify)
- [Bot encryption](#bot-encryption)
- [Handles](#handles)
  - [Handles under their own subdomain](#handles-under-their-own-subdomain)
  - [Handles on more domains](#handles-on-more-domains)
  - [The domain itself as a handle](#the-domain-itself-as-a-handle)
- [Letting apps find the bridge](#letting-apps-find-the-bridge)
- [Things to know before going live](#things-to-know-before-going-live)

## Requirements

- A domain whose **subdomains you control**. ATProto handles are hostnames, so each user's handle is its own subdomain (`alice.example.org`) and has to answer over HTTPS. There is no way around this in the protocol: a handle can't be a path like `example.org/alice`.
- A **wildcard DNS record and wildcard TLS certificate** for that domain (steps 1 and 2 below).
- A reverse proxy (nginx in the examples) in front of the bridge.
- Python 3.12 or newer (developed and run on 3.14), or Docker.
- Optionally, `ffmpeg` (with libx264), to publish animated GIFs as video Bluesky plays like a GIF, to convert videos Bluesky can't play to MP4, and to give mirrored videos a thumbnail. Without it GIFs go out as still images, other video formats as link cards, and videos come in without a thumbnail. The Docker image includes it.

## 1. DNS

Add two things at your DNS provider, both pointing at the server your reverse proxy runs on:

| Record | Type | Value | Purpose |
|---|---|---|---|
| `*.example.org` | `A` (and `AAAA` if you use IPv6) | your server's IP | every user's handle hostname |
| `pds.example.org` | `A`/`AAAA` | your server's IP | the PDS itself (`bridge.public_base_url`) |

The second record is only needed if you want it explicit, or if the PDS lives somewhere other than under the wildcard: `pds.example.org` is already covered by `*.example.org`. Any hostname you control works for the PDS; it doesn't have to be called `pds`.

Existing subdomains are unaffected. An explicit record (`matrix.example.org`, `www.example.org`, ...) always takes priority over the wildcard, and the bridge refuses to hand out a handle that clashes with one (see [Handles](#handles)).

## 2. Wildcard TLS certificate

Let's Encrypt only issues wildcard certificates through the DNS-01 challenge, so the usual HTTP-based certbot setup isn't enough. With a certbot DNS plugin for your provider:

```sh
certbot certonly --dns-<provider> -d '*.example.org' -d 'example.org'
```

If your provider has no plugin or API, [acme-dns](https://github.com/joohoi/acme-dns) works with any provider: you add one `_acme-challenge` CNAME record by hand, once, and renewals are automatic from then on.

## 3. nginx

`deploy/nginx.conf.example` has two server blocks to add to your existing nginx config:

- A **wildcard block** (`server_name *.example.org`) that passes only `/.well-known/atproto-did` and the bridge's own routing check to the bridge. This is what makes handles resolve.
- A **PDS block** (`server_name pds.example.org`) that passes `/xrpc/` (including the long-lived firehose WebSocket relays connect to), `/media/`, `/.well-known/did.json` and the room widget (`/widget`).

Copy them in, replace `example.org` and the certificate paths, then `nginx -t && systemctl reload nginx`. Four things in that file matter and are easy to lose when adapting it:

- `proxy_set_header Host $host;` is required. The bridge decides whose DID to return from the `Host` header alone.
- The `/xrpc/` location needs the WebSocket upgrade headers and long timeouts, or Bluesky's relay can't stay subscribed and your users' posts never leave the server.
- Nothing under `/_bridge/admin` or `/_matrix/` should be reachable publicly. The example returns 404 for everything it doesn't list.
- Leave cross-origin (CORS) handling to the bridge. It answers `OPTIONS` requests and sets `Access-Control-Allow-Origin: *` on `/xrpc/` and `/.well-known/` itself, which is what lets browser-based ATProto tools read your server. Don't add an `add_header Access-Control-Allow-Origin` of your own to these blocks (a doubled header is rejected by browsers) and don't answer or block `OPTIONS` in nginx.

Your existing server blocks keep working: nginx always prefers a block with an exact `server_name` over the wildcard one.

## 4. Install and configure

**Natively:**

```sh
./scripts/setup.sh
```

This creates a virtualenv, installs `requirements.txt`, and generates `config.yaml` from `config.example.yaml` with fresh random AppService tokens.

**In Docker:** copy `config.example.yaml` to `config.yaml` yourself and replace the two `*_replace_me` tokens (`python3 -c 'import secrets; print(secrets.token_hex(32))'` generates one).

Then edit `config.yaml`. At minimum set:

- `bridge.domain`: the domain handles live under (`example.org`, or a subdomain of it: see [Handles under their own subdomain](#handles-under-their-own-subdomain)).
- `bridge.public_base_url`: the PDS address from step 1 (`https://pds.example.org`). **Choose this before creating any account.** It is written into every account's public identity record.
- `synapse.base_url` and `synapse.server_name`: your homeserver.
- `handles.reserved`: subdomains you use or plan to use, so nobody can claim them as a handle.

`config.example.yaml` documents each of its settings inline (bot name and avatar, command prefix, ghost prefix, space and notifications room names). It is deliberately short: everything else has a default, and [CONFIG.md](CONFIG.md) is the full reference (MSC4501 behaviour, chat, backfill defaults, admins, and more).

## 5. Register the AppService with your homeserver

**Natively:**

```sh
.venv/bin/python -m bridge.appservice config.yaml appservice-registration.yaml
```

**In Docker**, the same module as a one-off run with the entrypoint overridden:

```sh
docker run --rm --entrypoint python \
  -v $(pwd)/config.yaml:/config/config.yaml:ro \
  -v bridge-data:/data \
  ghcr.io/haven-organization/matrix-appservice-atproto:latest \
  -m bridge.appservice /config/config.yaml /data/appservice-registration.yaml
```

That writes the file into the `bridge-data` volume (the only place the container can write). Copy it out to wherever your homeserver can read it:

```sh
docker run --rm --entrypoint cat -v bridge-data:/data \
  ghcr.io/haven-organization/matrix-appservice-atproto:latest \
  /data/appservice-registration.yaml > appservice-registration.yaml
```

The file depends only on `config.yaml`, so it doesn't matter that `docker compose` later names its own volume differently (`<project>_bridge-data`).

Add the resulting file's path to your homeserver's application-service config (`app_service_config_files` in `homeserver.yaml` for Synapse), then restart the homeserver.

## 6. Run the bridge

**Natively:**

```sh
.venv/bin/python main.py
```

Or install `deploy/matrix-appservice-atproto.service` to run it under systemd (see that file for the expected user and paths).

**In Docker:** the `Dockerfile` runs the exact same code. Three settings in `config.yaml` need a container-specific value first:

- `bridge.listen_host` must be `0.0.0.0`, not the native default `127.0.0.1`. Otherwise nothing outside the container can reach it, even with the port published.
- With the default SQLite storage, `storage.data_dir` must be `/data` (not the native default `./data`). That's the volume the image creates and can write to as its non-root user.
- `bridge.internal_base_url` must be an address your homeserver can reach the container at (for example `http://bridge:8091` on a shared Docker network). It is written into the registration file, so set it before step 5.

The container runs as a fixed, non-root `bridge` user, UID/GID `999:999`. A named volume (like `bridge-data` here) needs nothing extra. A bind mount needs the host directory owned by that UID/GID first (`chown -R 999:999 ./data`); on a host with SELinux enforcing, also add the `:z` suffix to the mount.

A prebuilt multi-arch image (amd64/arm64) is published to `ghcr.io/haven-organization/matrix-appservice-atproto` on every push to `main`. Simplest form, standalone:

```sh
docker run -d --name matrix-appservice-atproto \
  -p 127.0.0.1:8091:8091 \
  -v $(pwd)/config.yaml:/config/config.yaml:ro \
  -v bridge-data:/data \
  ghcr.io/haven-organization/matrix-appservice-atproto:latest
```

Or copy `docker-compose.example.yml` to `docker-compose.yml`, adjust it to your setup (it wires in an existing containerized Synapse via an external network; see the file's own comments), then:

```sh
docker compose up -d
```

To build from your own checkout instead of pulling the published image (e.g. to test an unreleased change), `docker build -t matrix-appservice-atproto .` and use that tag in place of the `ghcr.io/...` one above, or swap `docker-compose.example.yml`'s `image:` line for `build: .`.

## 7. Verify

A few seconds after starting, the bridge checks its own wildcard routing through the public internet and logs the result:

```
Wildcard handle routing for *.example.org reaches this bridge
```

A warning there instead means step 1, 2 or 3 isn't right yet, and no handle will be granted until it is. The PDS hostname can be checked by hand:

```sh
# The PDS answers, and names itself did:web:pds.example.org
curl https://pds.example.org/xrpc/com.atproto.server.describeServer
# Its identity document
curl https://pds.example.org/.well-known/did.json
# Browsers on other sites may read it: expect "access-control-allow-origin: *", exactly once
curl -si -H 'Origin: https://example.com' https://pds.example.org/.well-known/did.json | grep -i access-control
```

Then, from any Matrix client, invite the bot (`@bluesky:example.org` by default) to a room and send `]create profile`.

The room widget is the bridge's own page, and checks who is using it by asking your homeserver at `synapse.base_url`. These confirm both ends:

```sh
# The page is reachable: expect 200
curl -s -o /dev/null -w '%{http_code}\n' https://pds.example.org/widget
# From the bridge's machine, the homeserver checks widget sign-ins:
# expect M_UNKNOWN_TOKEN (a 404 means that listener doesn't serve the "openid" resource)
curl -s 'http://localhost:8008/_matrix/federation/v1/openid/userinfo?access_token=x'
```

Once an account exists, these confirm the rest of the network can find it (ATProto has no `nodeinfo`; this is what other servers look at instead). Replace `alice` with the account's handle:

```sh
# The handle's hostname names the account: prints its did:plc:...
curl https://alice.example.org/.well-known/atproto-did
# Bluesky's relay is subscribed to your PDS: expect "status":"active"
curl 'https://bsky.network/xrpc/com.atproto.sync.getHostStatus?hostname=pds.example.org'
# Bluesky resolves the handle to the same DID
curl 'https://public.api.bsky.app/xrpc/com.atproto.identity.resolveHandle?handle=alice.example.org'
```

## Bot encryption

Optional, off by default. With it on, the bot reads and answers commands in encrypted rooms and DMs, and posts encrypted into encrypted rooms it serves (see [CONFIG.md](CONFIG.md#bridgeencryption)). It needs:

1. The Postgres storage backend (`storage.backend: postgresql`).
2. The encryption libraries, in the bridge's virtualenv: `.venv/bin/pip install -r requirements-e2ee.txt` (mautrix with python-olm). The Docker image doesn't include them.
3. Homeserver support for to-device events and device lists in appservice transactions (MSC2409, MSC3202) and for appservice-created devices (MSC4190). On Synapse, in `homeserver.yaml`:

   ```yaml
   experimental_features:
     msc3202_transaction_extensions: true
     msc2409_to_device_messages_enabled: true
   ```

4. The bridge's settings in `config.yaml`:

   ```yaml
   bridge:
     encryption:
       enabled: true
       pickle_key: "<a long random string, never changed afterwards>"
   ```

5. These keys in the registration file. Regenerating it as in [step 5](#5-register-the-appservice-with-your-homeserver) adds them once encryption is enabled, or add them by hand:

   ```yaml
   receive_ephemeral: true
   de.sorunome.msc2409.push_ephemeral: true
   org.matrix.msc3202: true
   io.element.msc4190: true
   ```

Restart the homeserver, then the bridge. On its first start the bridge creates the bot's device, uploads its keys and cross-signs it; the device is reused on every later start.

## Handles

A user's handle is `<their Matrix username>.<bridge.domain>`. Because that is a real hostname on your domain, three layers decide which names may be handed out, all applied before anyone is granted one:

1. A built-in list of names any site is likely to care about (`www`, `mail`, `admin`, `login`, `api`, `matrix`, ...).
2. `handles.reserved` in `config.yaml`: your site's own subdomains, as exact labels or globs.
3. A live check that the hostname really reaches this bridge and not some other service (`handles.verify_routing`), which catches any subdomain that already exists.

### Handles under their own subdomain

Handles don't have to sit directly under your main domain. `bridge.domain` is separate from the homeserver's name (`synapse.server_name`), so you can put handles one level down and keep them out of the way of your other subdomains entirely:

```yaml
bridge:
  domain: at.example.org        # @alice:example.org -> alice.at.example.org
  public_base_url: https://pds.example.org
synapse:
  server_name: example.org
```

Everything in steps 1 to 3 then applies to that name instead:

- **DNS:** the wildcard record is `*.at.example.org`.
- **Certificate:** it must be for `*.at.example.org`. A `*.example.org` certificate does not cover it, because a wildcard matches exactly one level.
- **nginx:** the wildcard block's `server_name` is `*.at.example.org`.

The PDS address (`bridge.public_base_url`) is unaffected and can stay wherever you like.

Decide this before creating accounts. Changing `bridge.domain` later only affects accounts created afterwards; existing ones keep the handle they have.

### Handles on more domains

With `bridge.additional_domains` (see [CONFIG.md](CONFIG.md#bridgeadditional_domains)), users of another homeserver get their handles on that homeserver's own domain (`@alice:example.com` gets `alice.example.com`), once a bridge admin lets them use the bridge (`]allow`), as do users of other homeservers whose grant names that domain. Each such domain needs steps 1 to 3 again: a `*.example.com` wildcard record and certificate, and an nginx wildcard block for it passing `/.well-known/atproto-did` and `/_bridge/handle-probe/` to the bridge with the `Host` header kept. The bridge answers nothing else on those hostnames. The additional domain's own `public_base_url` is a separate block, and the PDS of the identities on that domain: give it the same locations as the primary PDS block in `deploy/nginx.conf.example` (`/xrpc/` with the WebSocket upgrade headers and long timeouts for the firehose, `/media/`, `= /.well-known/did.json`, `= /widget` and `/widget/`), with the `Host` header kept, as the bridge tells its addresses apart by it. At startup the bridge checks the wildcard routing of every domain and logs the result for each.

#### A bot of its own on that domain

If the homeserver serves the additional domain's `matrix_server_name` too, its users can talk to a bot on their own server name (`@bluesky:example.com`) instead of the primary one (`@bluesky:example.org`). That bot is a second appservice registration, sent to the same bridge: it joins rooms those users invite it to, answers their commands there, and creates and runs the rooms the bridge makes for each of them (Profile Room, space, notifications room, the bot's seat in their chat rooms). Ghosts, Remote User Rooms and mirroring stay with the primary bot, except that this bot joins a Remote User Room to invite its own users there (and stays).

1. Generate two more tokens (`python3 -c 'import secrets; print(secrets.token_hex(32))'`, twice) and put them in that entry as `as_token` and `hs_token`.
2. Write the second registration file, for example `appservice-registration-example-com.yaml`:

   ```yaml
   id: matrix-atproto-bridge-example-com
   url: http://127.0.0.1:8091          # the same as the primary registration's url
   as_token: "<that entry's as_token>"
   hs_token: "<that entry's hs_token>"
   sender_localpart: bluesky           # appservice.bot_localpart
   rate_limited: false
   namespaces:
     users:
       - exclusive: true
         regex: '@bluesky:example\.com'
     aliases: []
     rooms: []
   ```

3. The primary registration's user regexes must be pinned to the primary server name, so they no longer match the new bot: `'@at_.*:example\.org'` and `'@bluesky:example\.org'`. Regenerate it with `python -m bridge.appservice` once the tokens are in config.yaml, which pins them.
4. List the new file in `app_service_config_files` too, and tell the homeserver which of its server names the registration belongs to, with whatever key it uses to place a registration on one of its other server names (e.g. `synaxis_server_name: example.com`; a homeserver serving a single server name can't host this bot). Then restart the homeserver and the bridge.

### The domain itself as a handle

A site's own account can have the bare domain as its handle (`example.org`, as `bsky.app/profile/example.org`) rather than a name under it. Only a bridge admin may take one, on the domain their own handles are on (`handles.domain_handles`, `admins` by default; `off` for nobody), so an ordinary user can never speak for the site.

1. **Route it.** ATProto checks the handle at `https://example.org/.well-known/atproto-did`, which the wildcard block doesn't cover: it belongs to whatever serves `example.org` itself (often the website or the homeserver's well-known files). Add two locations to that server block, passing the `Host` header through as everywhere else:

   ```nginx
   location = /.well-known/atproto-did {
       proxy_set_header Host $host;
       proxy_pass http://matrix_appservice_atproto;
   }
   location ^~ /_bridge/handle-probe/ {
       proxy_set_header Host $host;
       proxy_pass http://matrix_appservice_atproto;
   }
   ```

   `curl https://example.org/.well-known/atproto-did` should now answer `No such handle` from the bridge, with a 404. On an additional domain the bridge answers only those two paths on its bare name too. Alternatively, a DNS record `_atproto.example.org TXT "did=<the DID>"` proves the handle without any web server, but you can only add it once the DID exists, and the bridge's own routing check still needs the second location (or `handles.verify_routing: false`).
2. **Make yourself a bridge admin** if you aren't: add your Matrix ID to `bridge.admins` and restart the bridge.
3. **Create it.** As that admin, `]create profile example.org` makes a new identity with that handle and a new Profile Room. Or, to use a room you already have, mark it as your profile room (MSC4501 `profile_user_id` naming you) and choose it in the widget's Create Profile, with `example.org` as the handle. Bridge admins have no identity limit, so it doesn't use up one of yours.
4. **Check it:** `curl https://example.org/.well-known/atproto-did` prints the account's `did:plc:`, and `bsky.app/profile/example.org` shows the profile once Bluesky's relay has crawled the PDS.

The handle stays with that identity like any other; deleting the identity (`]delete profile`) frees it.

## Letting apps find the bridge

An app that ships this bridge's widget (see `python -m bridge.widget_export`) lets someone without a bridge sign in to one: their own homeserver's, or any address they type. To be found that way, list the bridge in your homeserver's `/.well-known/matrix/client`, which homeservers already serve to apps with CORS open, under `software.haven.bridges`, keyed `atproto`. Your homeserver's users then find it by choosing "Your homeserver", and anyone else by typing your server's address, which finds all three of these bridges:

```json
{
  "m.homeserver": {"base_url": "https://matrix.example.org"},
  "software.haven.bridges": {
    "activitypub": "https://bridge.example.org",
    "atproto": "https://pds.example.org",
    "nostr": "https://nostr.example.org"
  },
  "software.haven.bridge_bots": {
    "activitypub": "@fediverse:example.org",
    "atproto": "@bluesky:example.org",
    "nostr": "@nostr:example.org"
  }
}
```

`software.haven.bridge_bots` names each bridge's bot (its `sender_localpart` on your server name). Apps trust a remote user's handle (`software.haven.verified_connection`, see [`bridge.msc4607_profile_connections`](CONFIG.md#bridgemsc4607_profile_connections)) only when that bot sent it, so list it here if you turn that setting on. Users of another server name of the same homeserver have the same bots.

Each value is the address the bridge serves `/widget` at: its main one, or in an additional domain's own well-known that domain's `public_base_url`. Typing the bridge's own address also works: the widget checks that `/widget/bundle/manifest.json` there names a Bluesky bridge (`"bridge": "atproto"`).

## Things to know before going live

- **Creating an account is public and permanent.** Each account gets a DID registered with the public PLC directory. `]delete profile` retires it for good, but the public record that it existed stays.
- **Back up `data/bridge.db`** (or the Postgres database, if you use that backend). It holds the signing keys every account's identity depends on. Posts can be regenerated from Matrix; the keys can't.
