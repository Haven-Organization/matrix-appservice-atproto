"""Matrix AppService registration file generator.

Synapse needs a registration YAML (referenced from its ``homeserver.yaml``
via ``app_service_config_files``) describing this bridge: its tokens, the
namespace of virtual users it owns, and the URL Synapse should push events
to. This module builds that file from ``config.yaml`` so the two never
drift out of sync.

Usage::

    python -m bridge.appservice config.yaml appservice-registration.yaml
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import yaml

from bridge.config import BridgeConfig, load_config
from bridge.domain_bots import domain_bots


def build_registration(config: BridgeConfig) -> dict[str, Any]:
    """Build the registration document as a plain dict (ready to dump as YAML)."""
    as_section = config.appservice
    # With an additional domain's bot (its own registration, see
    # bridge.domain_bots) this one's users must be pinned to this server
    # name, or they would take in that bot too.
    pinned = f":{re.escape(config.synapse.server_name)}" if domain_bots(config) else ""
    registration: dict[str, Any] = {
        "id": as_section.id,
        "url": config.bridge.resolved_internal_base_url(),
        "as_token": as_section.as_token,
        "hs_token": as_section.hs_token,
        "sender_localpart": as_section.bot_localpart,
        "rate_limited": False,
        "namespaces": {
            # No ":server" suffix on either regex unless pinned (above):
            # Synapse matches these as an unanchored prefix against the full
            # MXID, and including the domain has been seen to stop it
            # pushing any events at all.
            "users": [
                {"exclusive": True, "regex": f"@{as_section.user_prefix}.*{pinned}"},
                {"exclusive": True, "regex": f"@{as_section.bot_localpart}{pinned}"},
            ],
            "aliases": [],
            "rooms": [],
        },
    }
    if config.bridge.encryption.enabled:
        # Bot encryption (bridge.e2ee): to-device events and device lists in
        # transactions (MSC2409, MSC3202), and a device without login (MSC4190).
        registration.update({
            "receive_ephemeral": True,
            "de.sorunome.msc2409.push_ephemeral": True,
            "org.matrix.msc3202": True,
            "io.element.msc4190": True,
        })
    return registration


def write_registration(config: BridgeConfig, output_path: str | Path) -> Path:
    """Build and write the registration YAML, returning the path written."""
    path = Path(output_path)
    with path.open("w", encoding="utf-8") as fh:
        yaml.safe_dump(build_registration(config), fh, default_flow_style=False, sort_keys=False)
    return path


def main(argv: list[str]) -> int:
    if len(argv) > 2:
        print("Usage: python -m bridge.appservice [config.yaml] [output_path]", file=sys.stderr)
        return 2
    config = load_config(argv[0] if argv else None)
    written = write_registration(config, argv[1] if len(argv) == 2 else config.appservice.registration_path)
    print(f"Wrote AppService registration to {written}")
    print("Add this path to your homeserver.yaml's `app_service_config_files` list and restart Synapse.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
