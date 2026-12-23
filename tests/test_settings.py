import copy
import importlib.machinery
import importlib.util
from pathlib import Path
import unittest

PATH = Path(__file__).resolve().parent.parent / "changeover"
LOADER = importlib.machinery.SourceFileLoader("changeover", str(PATH))
SPEC = importlib.util.spec_from_loader("changeover", LOADER)
tool = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(tool)

CONFIG = {"services": {"web": {"image": "app:1"}, "worker": {"image": "app:1"}, "job": {"image": "app:1"}},
          "x-changeover": {"groups": {"app": {"version": "TAG", "services": ["web"]}}}}


def changeover_services(config, *names):
    return tool.only(config, names)["services"]


class Settings(unittest.TestCase):
    def read(self, **group):
        config = copy.deepcopy(CONFIG)
        config["x-changeover"]["groups"]["app"].update(group)
        return tool.read_settings(config)

    def test_defaults(self):
        settings = self.read()
        self.assertEqual((settings["proxy_delay"], settings["drain_file"]), (30, "/tmp/draining"))
        self.assertEqual(settings["groups"]["app"]["services"], {"web": {"mode": "rolling", "before_start": "", "fingerprint": None}})

    def test_hooks_and_dollars(self):
        group = self.read(before_deploy=["job", {"service": "job", "command": "sh -c 'echo $$HOME'"}])["groups"]["app"]
        self.assertEqual(group["before_deploy"], [{"service": "job", "command": []},
                                                  {"service": "job", "command": ["sh", "-c", "echo $HOME"]}])

    def test_mistakes(self):
        for group, message in (
                ({"services": ["wbe"]}, "no service wbe"),
                ({"services": ["web", "web"]}, "listed twice"),
                ({"services": [{"name": "web", "mode": "fast"}]}, "mode must be"),
                ({"services": [{"name": "web", "moed": "recreate"}]}, "unknown moed"),
                ({"services": [{"name": "web", "fingerprint": "a b"}]}, "name of an image label"),
                ({"services": []}, "must be a list"),
                ({"version": "${TAG}"}, "version must name"),
                ({"after_deploy": [{"command": "x"}]}, "needs a service"),
                ({"before_deploy": ["jbo"]}, "no service jbo")):
            with self.subTest(message), self.assertRaisesRegex(tool.Failure, message):
                self.read(**group)

    def test_missing_section(self):
        with self.assertRaisesRegex(tool.Failure, "no x-changeover"):
            tool.read_settings({"services": {}})


class Rules(unittest.TestCase):
    def test_references(self):
        for ref, repository, tag in (
                ("ghcr.io/me/app:1.2", "ghcr.io/me/app", "1.2"),
                ("localhost:5000/app", "localhost:5000/app", None),
                ("docker.io/library/nginx:alpine", "nginx", "alpine"),
                ("app@sha256:" + "a" * 64, "app", None),
                ("app:3@sha256:" + "a" * 64, "app", "3"),
                ("sha256:" + "a" * 64, "sha256", None)):
            with self.subTest(ref):
                self.assertEqual((tool.repository(ref), tool.tag_of(ref)), (repository, tag))

    def test_what_cannot_run_twice(self):
        changeover = tool.Changeover(tool.Terminal())
        for extra, message in (({"container_name": "x"}, "container_name"), ({"network_mode": "host"}, "network"),
                               ({"ports": [{"target": 80, "published": "80"}]}, "port")):
            config = {"services": {"web": extra}}
            with self.subTest(message):
                with self.assertRaisesRegex(tool.Failure, message):
                    changeover.check_config(config, {"web": {"mode": "rolling"}})
                changeover.check_config(config, {"web": {"mode": "recreate"}})
        changeover.check_config({"services": {"web": {"ports": [{"target": 80}]}}}, {"web": {"mode": "rolling"}})

    def test_only_keeps_what_a_release_needs(self):
        config = {"name": "x", "services": {
            "web": {"depends_on": {"db": {}}, "network_mode": "service:vpn"}, "vpn": {"volumes_from": ["data:ro"]},
            "data": {}, "db": {"environment": {"PASSWORD": "secret"}}}}
        self.assertEqual(changeover_services(config, "web"), {
            "web": {"network_mode": "service:vpn"}, "vpn": {"volumes_from": ["data:ro"]}, "data": {}})
        self.assertIn("depends_on", config["services"]["web"])

    def test_replicas(self):
        self.assertEqual(tool.replicas({}, 0), 1)
        self.assertEqual(tool.replicas({}, 3), 3)
        self.assertEqual(tool.replicas({"deploy": {"replicas": 2}}, 3), 2)
        self.assertEqual(tool.replicas({"scale": 4}, 1), 4)

    def test_the_image_is_not_part_of_the_hash(self):
        self.assertEqual(tool.config_hash({"image": "a", "x": 1}), tool.config_hash({"image": "b", "x": 1}))
        self.assertNotEqual(tool.config_hash({"x": 1}), tool.config_hash({"x": 2}))


if __name__ == "__main__":
    unittest.main()
