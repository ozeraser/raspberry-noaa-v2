"""Tests: loading plugin folders, validation messages, settings resolution, config/plugins.yml.

Run: cd ~/raspberry-noaa-v2 && python3 -m unittest station.tests.test_plugins -v
"""
from __future__ import annotations

import unittest

from station.config import ConfigError, load_plugins_file
from station.plugin import PluginError, load_all_plugins, load_plugin
from station.plugin_settings import resolve_settings, settings_environment
from station.tests.helpers import TOY_ACQUIRE, TOY_PLUGIN_YAML, TestStation


class PluginLoadingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.station = TestStation()

    def tearDown(self) -> None:
        self.station.cleanup()

    def add(self, yaml_text: str, name: str = "toy", steps: dict | None = None, executable: bool = True):
        return self.station.add_plugin(name, yaml_text, {"acquire": TOY_ACQUIRE} if steps is None else steps,
                                       executable)

    def assert_load_error(self, yaml_text: str, *expected_parts: str, name: str = "toy") -> str:
        folder = self.add(yaml_text, name)
        with self.assertRaises(PluginError) as caught:
            load_plugin(folder)
        message = str(caught.exception)
        self.assertIn(str(folder / "plugin.yaml"), message)
        for part in expected_parts:
            self.assertIn(part, message)
        return message

    def test_valid_plugin_loads_with_all_fields(self) -> None:
        plugin = load_plugin(self.add(TOY_PLUGIN_YAML))
        self.assertEqual(plugin.name, "toy")
        self.assertEqual(plugin.devices, ["sdr"])
        self.assertEqual(plugin.memory_mb, 50)
        self.assertEqual(plugin.targets[0].satellites, ["METEOR-M2 3"])
        self.assertEqual(plugin.settings["gain"].default, 10.5)
        self.assertEqual(plugin.raw_data.folder, "toy")
        self.assertIsNotNone(plugin.step_path("acquire"))
        self.assertIsNone(plugin.step_path("process"))

    def test_missing_name_is_reported_with_field(self) -> None:
        text = TOY_PLUGIN_YAML.replace("    name: toy\n", "")
        self.assert_load_error(text, "field 'name'", "is required")

    def test_name_must_match_folder(self) -> None:
        self.assert_load_error(TOY_PLUGIN_YAML, "field 'name'", "folder name 'other'", name="other")

    def test_unknown_top_level_field(self) -> None:
        text = TOY_PLUGIN_YAML.replace("name: toy", "name: toy" + chr(10) + "    memroy_mb: 3")
        self.assert_load_error(text, "field 'memroy_mb'", "unknown field")

    def test_bad_setting_default_names_the_setting(self) -> None:
        text = TOY_PLUGIN_YAML.replace("default: 10.5", "default: high")
        self.assert_load_error(text, "field 'settings.gain.default'", "must be a number")

    def test_default_outside_limits(self) -> None:
        text = TOY_PLUGIN_YAML.replace("default: 10.5", "default: 99")
        self.assert_load_error(text, "settings.gain.default", "50 or less")

    def test_choice_default_must_be_a_choice(self) -> None:
        text = TOY_PLUGIN_YAML.rstrip(" ") + (
            "      source:\n        type: choice\n        default: radio\n"
            "        choices: [rtlsdr, airspy]\n        description: Receiver.\n")
        self.assert_load_error(text, "settings.source.default", "rtlsdr, airspy")

    def test_planned_target_types_are_explained(self) -> None:
        text = TOY_PLUGIN_YAML.replace("type: satellite_pass", "type: sky_target")
        self.assert_load_error(text, "targets[0].type", "planned but not supported yet")

    def test_unknown_tle_source(self) -> None:
        text = TOY_PLUGIN_YAML.replace("tle_source: weather", "tle_source: active")
        self.assert_load_error(text, "targets[0].tle_source", "weather, amateur")

    def test_enabled_setting_must_be_bool_setting(self) -> None:
        text = TOY_PLUGIN_YAML.replace('satellites: ["METEOR-M2 3"]',
                                       'satellites: ["METEOR-M2 3"]\n        enabled_setting: gain')
        self.assert_load_error(text, "targets[0].enabled_setting", "bool setting")

    def test_memory_must_be_positive_whole_number(self) -> None:
        text = TOY_PLUGIN_YAML.replace("memory_mb: 50", "memory_mb: lots")
        self.assert_load_error(text, "field 'memory_mb'", "whole number")

    def test_missing_acquire_program(self) -> None:
        folder = self.add(TOY_PLUGIN_YAML, steps={})
        with self.assertRaises(PluginError) as caught:
            load_plugin(folder)
        self.assertIn("acquire: file is missing", str(caught.exception))

    def test_step_not_executable(self) -> None:
        folder = self.add(TOY_PLUGIN_YAML, executable=False)
        with self.assertRaises(PluginError) as caught:
            load_plugin(folder)
        self.assertIn("not executable", str(caught.exception))

    def test_broken_plugin_does_not_stop_the_others(self) -> None:
        self.add(TOY_PLUGIN_YAML)
        self.add(TOY_PLUGIN_YAML.replace("name: toy", "name: broken").replace("priority: 5", "priority: x"),
                 name="broken")
        plugins, errors = load_all_plugins(self.station.plugins_dir)
        self.assertEqual([plugin.name for plugin in plugins], ["toy"])
        self.assertEqual(len(errors), 1)
        self.assertIn("broken/plugin.yaml: field 'priority'", errors[0])


class SettingsResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.station = TestStation()
        text = TOY_PLUGIN_YAML.replace("description: Receiver gain in dB.",
                                       "description: Receiver gain in dB.\n        station_config: TOY_GAIN")
        self.plugin = load_plugin(self.station.add_plugin("toy", text, {"acquire": TOY_ACQUIRE}))
        self.yml_path = self.station.home / "config" / "plugins.yml"

    def tearDown(self) -> None:
        self.station.cleanup()

    def test_default_used_when_nothing_else(self) -> None:
        values, warnings = resolve_settings(self.plugin, {}, {}, self.yml_path)
        self.assertEqual(values["gain"], 10.5)
        self.assertEqual(warnings, [])

    def test_station_config_beats_default(self) -> None:
        values, _ = resolve_settings(self.plugin, {}, {"TOY_GAIN": "29.7"}, self.yml_path)
        self.assertEqual(values["gain"], 29.7)

    def test_override_beats_station_config(self) -> None:
        values, _ = resolve_settings(self.plugin, {"gain": 40}, {"TOY_GAIN": "29.7"}, self.yml_path)
        self.assertEqual(values["gain"], 40.0)

    def test_bad_station_value_warns_and_uses_default(self) -> None:
        values, warnings = resolve_settings(self.plugin, {}, {"TOY_GAIN": "loud"}, self.yml_path)
        self.assertEqual(values["gain"], 10.5)
        self.assertIn("TOY_GAIN", warnings[0])

    def test_bad_override_names_plugins_yml_and_field(self) -> None:
        with self.assertRaises(PluginError) as caught:
            resolve_settings(self.plugin, {"gain": 80}, {}, self.yml_path)
        self.assertIn(str(self.yml_path), str(caught.exception))
        self.assertIn("plugins.toy.settings.gain", str(caught.exception))

    def test_unknown_override_setting(self) -> None:
        with self.assertRaises(PluginError) as caught:
            resolve_settings(self.plugin, {"gian": 3}, {}, self.yml_path)
        self.assertIn("no setting called 'gian'", str(caught.exception))

    def test_environment_names_and_formats(self) -> None:
        environment = settings_environment({"gain": 10.5, "delete_raw_data": False, "min_elevation": 20})
        self.assertEqual(environment, {"SETTING_GAIN": "10.5", "SETTING_DELETE_RAW_DATA": "false",
                                       "SETTING_MIN_ELEVATION": "20"})


class PluginsFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.station = TestStation()
        self.path = self.station.home / "config" / "plugins.yml"

    def tearDown(self) -> None:
        self.station.cleanup()

    def test_missing_file_means_defaults(self) -> None:
        plugins_file = load_plugins_file(self.path)
        self.assertEqual(plugins_file.memory_budget_mb, 300)
        self.assertEqual(plugins_file.plan_source, "local")

    def test_values_are_read(self) -> None:
        self.station.write_plugins_yml("""\
            memory_budget_mb: 250
            plugins:
              toy:
                enabled: false
                settings:
                  gain: 12
            """)
        plugins_file = load_plugins_file(self.path)
        self.assertEqual(plugins_file.memory_budget_mb, 250)
        self.assertFalse(plugins_file.plugins["toy"].enabled)
        self.assertEqual(plugins_file.plugins["toy"].settings, {"gain": 12})

    def test_unknown_field_is_reported(self) -> None:
        self.station.write_plugins_yml("plugins:\n  toy:\n    enable: true\n")
        with self.assertRaises(ConfigError) as caught:
            load_plugins_file(self.path)
        self.assertIn("plugins.toy.enable", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
