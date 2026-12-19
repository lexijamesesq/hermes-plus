"""Exercise a strict consumer using the pinned host's manifest reader."""

import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from hermes_cli.plugins_manifest import parse_manifest_file, validate_config_schema
from linear.platform import register_platform
from linear.service import Service


class Settings(unittest.IsolatedAsyncioTestCase):
    async def test_profile_covers_issue_work(self) -> None:
        root = Path(__file__).resolve().parents[1] / "plugins" / "linear"
        manifest = parse_manifest_file(root / "plugin.yaml", root, "user", "")
        assert manifest is not None
        schema = manifest.config_schema
        identity = dict(workspace="org", team="team", app="bot", operator="person")
        self.assertFalse(validate_config_schema("linear", schema, identity))
        for missing in identity:
            partial = identity.copy()
            del partial[missing]
            self.assertTrue(validate_config_schema("linear", schema, partial), missing)

        def setting(key: str, default: object = None) -> object:
            self.assertIn(key, schema)
            return profile.get(key, default)

        origin = dict(workspace="work", chat_id="dm", user_id="actor")
        profile: dict[str, object] = dict(
            **identity,
            origins={"slack": ["actor"]},
            slack_dm={"workspace": "work", "channel": "dm"},
            read_only_recovery=True,
        )
        ctx = Mock()
        ctx.get_config.side_effect = setting
        service = Service(ctx)
        register_platform(ctx, service)
        service.client()
        with patch("linear.service.get_scoped_secret", return_value="actor"):
            service.token()
            self.assertTrue(service.slack_allowed(origin))
        self.assertTrue(service.waiting_for_answer({"asked": True}))
        self.assertTrue(await service.event({"action": "created"}))
        denied = await service.submit(
            "SYN-1",
            "Finding",
            "Title",
            ["Step"],
            {"platform": "cron", "job_id": "unknown"},
        )
        self.assertFalse(denied["success"])
