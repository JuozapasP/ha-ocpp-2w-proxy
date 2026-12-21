"""Tests for Home Assistant options and the generated runtime configuration."""

import configparser
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import yaml

from test_proxy import RENDER_PATH, load_module

renderer = load_module("render_config", RENDER_PATH)
CONFIG = yaml.safe_load(RENDER_PATH.with_name("config.yaml").read_text(encoding="utf-8"))
OPTIONS = {
    **CONFIG["options"],
    "primary_cp_id": "cloud-id",
    "secondary_url": "ws://homeassistant:9000/",
    "secondary_cp_id": "local-id",
}


class ConfigTests(unittest.TestCase):
    def test_passwords_are_independent_and_private(self):
        for backend in ("primary", "secondary"):
            key = f"{backend}_auth_password"
            self.assertEqual(CONFIG["schema"][key], "password?")
            self.assertNotIn(key, CONFIG["options"])

        with tempfile.TemporaryDirectory() as directory:
            options = Path(directory) / "options.json"
            ini = Path(directory) / "runtime.ini"
            primary = "test#%primary"
            secondary = "test;%=secondary"
            options.write_text(json.dumps({
                **OPTIONS,
                "primary_auth_password": primary,
                "secondary_auth_password": secondary,
                "log_level": "debug",
            }), encoding="utf-8")
            logs = io.StringIO()
            with contextlib.redirect_stdout(logs), contextlib.redirect_stderr(logs):
                self.assertEqual(renderer.main(["--options", str(options), "--output", str(ini)]), 0)

            self.assertEqual(ini.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(primary, logs.getvalue())
            self.assertNotIn(secondary, logs.getvalue())
            runtime = configparser.ConfigParser(interpolation=None)
            runtime.read(ini)
            self.assertEqual(runtime["ext-server"]["server_auth_password"], primary)
            self.assertEqual(runtime["ext-server"]["secondary_auth_password"], secondary)
            self.assertEqual(runtime["logging"]["websockets.client"], "INFO")

    def test_blank_passwords_are_omitted(self):
        ini, _ = renderer.render({**OPTIONS, "primary_auth_password": None, "secondary_auth_password": ""})
        self.assertNotIn("auth_password", ini)

    def test_ha_remote_start_id_tag_defaults_empty_and_validates(self):
        ini, _ = renderer.render(OPTIONS)
        self.assertIn("ha_remote_start_id_tag = \n", ini.replace("\r\n", "\n"))
        tagged, _ = renderer.render({**OPTIONS, "ha_remote_start_id_tag": "  TAG01  "})
        self.assertIn("ha_remote_start_id_tag = TAG01\n", tagged.replace("\r\n", "\n"))
        for value in ("tag with space", "x" * 21, "tag\nline"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(SystemExit, "ha_remote_start_id_tag"):
                    renderer.render({**OPTIONS, "ha_remote_start_id_tag": value})

    def test_invalid_options_fail_without_exposing_credentials(self):
        for key, value in (
            ("primary_url", "https://user:secret@example.com"),
            ("secondary_url", "ws://[::1"),
            ("secondary_url", "ws://homeassistant:99999/"),
            ("secondary_url", "ws://homeassistant:wrong/"),
            ("secondary_url", "ws://<HA_IP>:9000/"),
            ("secondary_url", "ws://home assistant/"),
            ("secondary_url", "ws://homeassistant:9000/?key=secret"),
            ("secondary_cp_id", "abc%2Fdef"),
            ("primary_cp_id", "<YOUR_CIRCLELINK_ID>"),
            ("primary_auth_password", "secret\nnewline"),
            ("secondary_auth_password", "secret "),
        ):
            with self.subTest(key=key, value=value):
                with self.assertRaisesRegex(SystemExit, key) as result:
                    renderer.render({**OPTIONS, key: value})
                self.assertNotIn("secret", str(result.exception))


if __name__ == "__main__":
    unittest.main()
