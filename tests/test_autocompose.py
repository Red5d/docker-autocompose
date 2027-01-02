import io
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

import docker
import yaml

from src import autocompose


class FakeContainerSummary:
    name = "svc"
    short_id = "abc123"


class FakeContainerWithAttrs:
    def __init__(self, attrs):
        self.attrs = attrs


class FakeContainers:
    def __init__(self, attrs):
        self._attrs = attrs
        self._summary = FakeContainerSummary()

    def list(self, **_kwargs):
        return [self._summary]

    def get(self, _cid):
        return FakeContainerWithAttrs(self._attrs)


class FakeNetwork:
    def __init__(self, name, internal=False):
        self.attrs = {"Name": name, "Internal": internal}


class FakeNetworks:
    def __init__(self, networks):
        self._networks = [FakeNetwork(name, internal) for name, internal in networks]

    def list(self):
        return self._networks


class FakeVolume:
    def __init__(self, attrs):
        self.attrs = attrs


class FakeVolumes:
    def __init__(self, volumes):
        self._volumes = volumes

    def get(self, name):
        if name not in self._volumes:
            raise docker.errors.NotFound(f"no such volume: {name}")
        return FakeVolume(self._volumes[name])


class FakeDockerClient:
    def __init__(self, attrs, networks, volumes=None):
        self.containers = FakeContainers(attrs)
        self.networks = FakeNetworks(networks)
        self.volumes = FakeVolumes(volumes or {})


def make_attrs(networks, healthcheck=None, mounts=None, **host_config):
    attrs = {
        "Name": "/svc",
        "HostConfig": {
            "CapAdd": None,
            "CapDrop": None,
            "CgroupParent": None,
            "Dns": None,
            "DnsSearch": None,
            "ExtraHosts": None,
            "Links": None,
            "LogConfig": {"Type": None, "Config": None},
            "SecurityOpt": None,
            "ShmSize": None,
            "StopTimeout": None,
            "Sysctls": None,
            "Tmpfs": None,
            "Ulimits": None,
            "VolumeDriver": None,
            "VolumesFrom": None,
            "IpcMode": None,
            "Privileged": None,
            "RestartPolicy": {"Name": None},
            "ReadonlyRootfs": None,
            "Devices": None,
            "PortBindings": {},
        },
        "Config": {
            "Env": None,
            "Image": "test:latest",
            "Labels": {},
            "Entrypoint": None,
            "User": None,
            "WorkingDir": None,
            "Domainname": None,
            "Hostname": None,
            "OpenStdin": None,
            "Tty": None,
            "Cmd": None,
            "ExposedPorts": {},
            "Healthcheck": healthcheck,
            "StopTimeout": None,
        },
        "NetworkSettings": {"Networks": networks, "MacAddress": None},
        "Mounts": mounts or [],
    }
    attrs["HostConfig"].update(host_config)
    if "StopTimeout" in host_config:
        attrs["Config"]["StopTimeout"] = host_config["StopTimeout"]
    return attrs


class GenerateTests(unittest.TestCase):
    def test_preserves_network_aliases(self):
        attrs = make_attrs(
            {
                "custom_net": {
                    "Aliases": ["svc", "db"],
                }
            }
        )
        fake_client = FakeDockerClient(attrs, networks=[("custom_net", False)])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, c_networks, _ = autocompose.generate("svc")

        self.assertEqual(cfile["svc"]["networks"], {"custom_net": {"aliases": ["svc", "db"]}})
        self.assertEqual(
            c_networks,
            {"custom_net": {"external": True, "name": "custom_net"}},
        )

    def test_serializes_healthcheck_config(self):
        attrs = make_attrs(
            {"custom_net": {}},
            healthcheck={
                "Test": ["CMD-SHELL", "echo ok"],
                "Interval": 1000000000,
                "Timeout": 2000000000,
                "Retries": 3,
                "StartPeriod": 3000000000,
            },
        )
        fake_client = FakeDockerClient(attrs, networks=[("custom_net", False)])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, _, _ = autocompose.generate("svc")

        self.assertEqual(
            cfile["svc"]["healthcheck"],
            {
                "test": ["CMD-SHELL", "echo ok"],
                "interval": "1000000000ns",
                "timeout": "2000000000ns",
                "retries": 3,
                "start_period": "3000000000ns",
            },
        )

    def test_escapes_dollar_signs_in_commands(self):
        attrs = make_attrs(
            {"bridge": {}},
            healthcheck={"Test": ["CMD-SHELL", 'test -n "$(pidof app)"']},
        )
        attrs["Config"]["Entrypoint"] = ["/bin/sh", "-c"]
        attrs["Config"]["Cmd"] = ["echo $HOME ${PORT:-80} && exec app"]
        fake_client = FakeDockerClient(attrs, networks=[])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, _, _ = autocompose.generate("svc")

        self.assertEqual(cfile["svc"]["entrypoint"], ["/bin/sh", "-c"])
        self.assertEqual(cfile["svc"]["command"], ["echo $$HOME $${PORT:-80} && exec app"])
        self.assertEqual(cfile["svc"]["healthcheck"]["test"], ["CMD-SHELL", 'test -n "$$(pidof app)"'])

    def test_simple_custom_network_uses_list_form(self):
        attrs = make_attrs({"custom_net": {}})
        fake_client = FakeDockerClient(attrs, networks=[("custom_net", True)])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, c_networks, _ = autocompose.generate("svc")

        self.assertEqual(cfile["svc"]["networks"], ["custom_net"])
        self.assertEqual(
            c_networks,
            {"custom_net": {"external": False, "name": "custom_net"}},
        )

    def test_exports_ulimits_as_mapping(self):
        attrs = make_attrs(
            {"bridge": {}},
            Ulimits=[
                {"Name": "nofile", "Hard": 65535, "Soft": 1024},
                {"Name": "core", "Hard": 0, "Soft": 0},
            ],
        )
        fake_client = FakeDockerClient(attrs, networks=[])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, _, _ = autocompose.generate("svc")

        self.assertEqual(
            cfile["svc"]["ulimits"],
            {"nofile": {"soft": 1024, "hard": 65535}, "core": {"soft": 0, "hard": 0}},
        )

    def test_exports_restart_policy(self):
        cases = [
            ({"Name": "on-failure", "MaximumRetryCount": 5}, "on-failure:5"),
            ({"Name": "on-failure", "MaximumRetryCount": 0}, "on-failure"),
            ({"Name": "on-failure"}, "on-failure"),
            ({"Name": "always", "MaximumRetryCount": 0}, "always"),
            ({"Name": "unless-stopped", "MaximumRetryCount": 0}, "unless-stopped"),
            ({"Name": "no", "MaximumRetryCount": 0}, None),
        ]
        for policy, expected in cases:
            with self.subTest(policy=policy):
                attrs = make_attrs({"bridge": {}}, RestartPolicy=policy)
                fake_client = FakeDockerClient(attrs, networks=[])

                with patch("src.autocompose.docker.from_env", return_value=fake_client):
                    cfile, _, _ = autocompose.generate("svc")

                self.assertEqual(cfile["svc"].get("restart"), expected)

    def test_exports_memory_limit(self):
        cases = [
            (536870912, {"resources": {"limits": {"memory": "536870912b"}}}),
            (0, None),
        ]
        for memory, expected in cases:
            with self.subTest(memory=memory):
                attrs = make_attrs({"bridge": {}}, Memory=memory)
                fake_client = FakeDockerClient(attrs, networks=[])

                with patch("src.autocompose.docker.from_env", return_value=fake_client):
                    cfile, _, _ = autocompose.generate("svc")

                self.assertEqual(cfile["svc"].get("deploy"), expected)

    def test_exports_cpu_limit(self):
        cases = [
            ({"NanoCpus": 1500000000}, {"cpus": "1.5"}),
            ({"NanoCpus": 10000000000}, {"cpus": "10"}),
            ({"NanoCpus": 10000000}, {"cpus": "0.01"}),
            ({"NanoCpus": 500000000, "Memory": 536870912}, {"cpus": "0.5", "memory": "536870912b"}),
            ({"NanoCpus": 0, "Memory": 0}, None),
        ]
        for host_config, limits in cases:
            with self.subTest(host_config=host_config):
                attrs = make_attrs({"bridge": {}}, **host_config)
                fake_client = FakeDockerClient(attrs, networks=[])

                with patch("src.autocompose.docker.from_env", return_value=fake_client):
                    cfile, _, _ = autocompose.generate("svc")

                expected = {"resources": {"limits": limits}} if limits else None
                self.assertEqual(cfile["svc"].get("deploy"), expected)

    def test_default_network_still_uses_network_mode(self):
        attrs = make_attrs({"bridge": {}})
        fake_client = FakeDockerClient(attrs, networks=[("bridge", False)])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, c_networks, _ = autocompose.generate("svc")

        self.assertEqual(cfile["svc"]["network_mode"], "bridge")
        self.assertNotIn("networks", cfile["svc"])
        self.assertIsNone(c_networks)

    def test_preserves_network_shared_with_another_container(self):
        attrs = make_attrs({}, NetworkMode="container:0123abc")
        attrs["Config"]["Hostname"] = "4567def"
        attrs["Config"]["ExposedPorts"] = {"80/tcp": {}}
        vpn = make_attrs({"bridge": {}})
        vpn["Name"] = "/vpn"
        fake_client = FakeDockerClient(attrs, networks=[])
        fake_client.containers.get = lambda cid: FakeContainerWithAttrs(vpn if cid == "0123abc" else attrs)

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, _, _ = autocompose.generate("svc")

        self.assertEqual(cfile["svc"]["network_mode"], "container:vpn")
        for key in ("hostname", "expose"):
            self.assertNotIn(key, cfile["svc"])

    def test_refers_to_service_when_both_containers_are_exported(self):
        services = {
            "vpn": {},
            "app": {"network_mode": "container:vpn"},
            "other": {"network_mode": "container:elsewhere"},
        }

        autocompose.use_service_network_modes(services)

        self.assertEqual(services["app"]["network_mode"], "service:vpn")
        self.assertEqual(services["other"]["network_mode"], "container:elsewhere")

    def test_preserves_static_ip_from_ipam_config(self):
        attrs = make_attrs(
            {
                "custom_net": {
                    "IPAMConfig": {"IPv4Address": "172.18.0.2", "IPv6Address": "fd00::2"},
                    "IPAddress": "172.18.0.2",
                }
            }
        )
        fake_client = FakeDockerClient(attrs, networks=[("custom_net", False)])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, _, _ = autocompose.generate("svc")

        self.assertEqual(
            cfile["svc"]["networks"],
            {"custom_net": {"ipv4_address": "172.18.0.2", "ipv6_address": "fd00::2"}},
        )

    def test_dynamically_assigned_ip_is_not_pinned(self):
        attrs = make_attrs({"custom_net": {"IPAMConfig": None, "IPAddress": "172.18.0.5"}})
        fake_client = FakeDockerClient(attrs, networks=[("custom_net", False)])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, _, _ = autocompose.generate("svc")

        self.assertEqual(cfile["svc"]["networks"], ["custom_net"])

    def test_serializes_host_config_fields(self):
        attrs = make_attrs(
            {"custom_net": {}},
            CapAdd=["NET_ADMIN"],
            ShmSize=536870912,
            StopTimeout=120,
            Sysctls={"net.ipv4.conf.all.rp_filter": "2"},
        )
        fake_client = FakeDockerClient(attrs, networks=[("custom_net", False)])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, _, _ = autocompose.generate("svc")

        self.assertEqual(cfile["svc"]["cap_add"], ["NET_ADMIN"])
        self.assertEqual(cfile["svc"]["shm_size"], 536870912)
        self.assertEqual(cfile["svc"]["stop_grace_period"], "120s")
        self.assertEqual(cfile["svc"]["sysctls"], {"net.ipv4.conf.all.rp_filter": "2"})

    def test_omits_host_config_fields_when_unset(self):
        attrs = make_attrs({"custom_net": {}}, StopTimeout=0)
        fake_client = FakeDockerClient(attrs, networks=[("custom_net", False)])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, _, _ = autocompose.generate("svc")

        for key in ("cap_add", "shm_size", "stop_grace_period", "sysctls"):
            self.assertNotIn(key, cfile["svc"])


    def test_get_client_uses_from_context_when_named(self):
        with patch("src.autocompose.docker.ContextAPI.get_context", return_value=object()) as mock_get_context, patch(
            "src.autocompose.docker.from_context", return_value="ctx-client"
        ) as mock_from_context, patch("src.autocompose.docker.from_env") as mock_from_env:
            self.assertEqual(autocompose.get_client("desktop-linux"), "ctx-client")

        mock_get_context.assert_called_once_with("desktop-linux")
        mock_from_context.assert_called_once_with("desktop-linux")
        mock_from_env.assert_not_called()

    def test_get_client_rejects_unknown_context(self):
        with patch("src.autocompose.docker.ContextAPI.get_context", return_value=None), patch(
            "src.autocompose.docker.from_context"
        ) as mock_from_context:
            with self.assertRaises(ValueError):
                autocompose.get_client("does-not-exist")

        mock_from_context.assert_not_called()

    def test_get_client_uses_from_env_by_default(self):
        with patch("src.autocompose.docker.from_env", return_value="env-client") as mock_from_env, patch(
            "src.autocompose.docker.from_context"
        ) as mock_from_context:
            self.assertEqual(autocompose.get_client(), "env-client")

        mock_from_env.assert_called_once_with()
        mock_from_context.assert_not_called()

    def test_generate_uses_named_context(self):
        attrs = make_attrs({"custom_net": {}})
        fake_client = FakeDockerClient(attrs, networks=[("custom_net", False)])

        with patch("src.autocompose.docker.ContextAPI.get_context", return_value=object()), patch(
            "src.autocompose.docker.from_context", return_value=fake_client
        ) as mock_from_context, patch("src.autocompose.docker.from_env") as mock_from_env:
            cfile, _, _ = autocompose.generate("svc", context="desktop-linux")

        mock_from_context.assert_called_once_with("desktop-linux")
        mock_from_env.assert_not_called()
        self.assertEqual(cfile["svc"]["networks"], ["custom_net"])


    def test_shared_bind_mount_uses_long_form(self):
        attrs = make_attrs(
            {"custom_net": {}},
            mounts=[
                {
                    "Type": "bind",
                    "Source": "/host/folder",
                    "Destination": "/container/folder",
                    "RW": True,
                    "Propagation": "shared",
                },
                {
                    "Type": "bind",
                    "Source": "/host/ro",
                    "Destination": "/container/ro",
                    "RW": False,
                    "Propagation": "rshared",
                },
            ],
        )
        fake_client = FakeDockerClient(attrs, networks=[("custom_net", False)])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, _, _ = autocompose.generate("svc")

        self.assertEqual(
            cfile["svc"]["volumes"],
            [
                {
                    "type": "bind",
                    "source": "/host/folder",
                    "target": "/container/folder",
                    "bind": {"propagation": "shared"},
                },
                {
                    "type": "bind",
                    "source": "/host/ro",
                    "target": "/container/ro",
                    "read_only": True,
                    "bind": {"propagation": "rshared"},
                },
            ],
        )

    def test_private_and_unpropagated_bind_mounts_keep_short_form(self):
        attrs = make_attrs(
            {"custom_net": {}},
            mounts=[
                {
                    "Type": "bind",
                    "Source": "/host/private",
                    "Destination": "/container/private",
                    "RW": True,
                    "Propagation": "private",
                },
                {
                    "Type": "bind",
                    "Source": "/host/plain",
                    "Destination": "/container/plain",
                    "RW": False,
                },
            ],
        )
        fake_client = FakeDockerClient(attrs, networks=[("custom_net", False)])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, _, _ = autocompose.generate("svc")

        self.assertEqual(
            cfile["svc"]["volumes"],
            ["/host/plain:/container/plain:ro", "/host/private:/container/private"],
        )


    def test_declares_named_volumes(self):
        attrs = make_attrs(
            {"bridge": {}},
            mounts=[{"Type": "volume", "Name": "data", "Destination": "/data", "RW": True}],
        )
        fake_client = FakeDockerClient(attrs, networks=[])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            _, _, reused = autocompose.generate("svc")
            cfile, _, created = autocompose.generate("svc", createvolumes=True)

        self.assertEqual(cfile["svc"]["volumes"], ["data:/data"])
        self.assertEqual(reused, {"data": {"external": True}})
        self.assertEqual(created, {"data": {}})

    def test_createvolumes_exports_volume_driver_options(self):
        attrs = make_attrs(
            {"bridge": {}},
            mounts=[{"Type": "volume", "Name": "cifs_mount", "Destination": "/data", "RW": True}],
        )
        options = {
            "type": "cifs",
            "device": "//server/share",
            "o": "username=u,password=p,vers=3.0",
        }
        fake_client = FakeDockerClient(
            attrs,
            networks=[],
            volumes={"cifs_mount": {"Driver": "local", "Options": options}},
        )

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            _, _, reused = autocompose.generate("svc")
            _, _, created = autocompose.generate("svc", createvolumes=True)

        self.assertEqual(reused, {"cifs_mount": {"external": True}})
        self.assertEqual(created, {"cifs_mount": {"driver_opts": options}})

    def test_createvolumes_exports_non_local_driver(self):
        attrs = make_attrs(
            {"bridge": {}},
            mounts=[{"Type": "volume", "Name": "nfs_mount", "Destination": "/data", "RW": True}],
        )
        fake_client = FakeDockerClient(
            attrs,
            networks=[],
            volumes={"nfs_mount": {"Driver": "nfs", "Options": {"o": "addr=host"}}},
        )

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            _, _, created = autocompose.generate("svc", createvolumes=True)

        self.assertEqual(
            created,
            {"nfs_mount": {"driver": "nfs", "driver_opts": {"o": "addr=host"}}},
        )

    def test_createvolumes_omits_default_local_volume(self):
        attrs = make_attrs(
            {"bridge": {}},
            mounts=[{"Type": "volume", "Name": "data", "Destination": "/data", "RW": True}],
        )
        fake_client = FakeDockerClient(
            attrs,
            networks=[],
            volumes={"data": {"Driver": "local", "Options": None}},
        )

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            _, _, created = autocompose.generate("svc", createvolumes=True)

        self.assertEqual(created, {"data": {}})

    def test_createvolumes_missing_volume_falls_back_to_empty(self):
        attrs = make_attrs(
            {"bridge": {}},
            mounts=[{"Type": "volume", "Name": "gone", "Destination": "/data", "RW": True}],
        )
        fake_client = FakeDockerClient(attrs, networks=[])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            _, _, created = autocompose.generate("svc", createvolumes=True)

        self.assertEqual(created, {"gone": {}})

    def test_createvolumes_output_renders_volume_options(self):
        attrs = make_attrs(
            {"bridge": {}},
            mounts=[{"Type": "volume", "Name": "cifs_mount", "Destination": "/data", "RW": True}],
        )
        fake_client = FakeDockerClient(
            attrs,
            networks=[],
            volumes={
                "cifs_mount": {
                    "Driver": "local",
                    "Options": {"type": "cifs", "device": "//server/share"},
                }
            },
        )

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, c_networks, c_volumes = autocompose.generate("svc", createvolumes=True)

        args = SimpleNamespace(version=3, plain=False)
        out = io.StringIO()
        with redirect_stdout(out):
            autocompose.render(cfile, args, c_networks, c_volumes)

        parsed = yaml.safe_load(out.getvalue())
        self.assertEqual(parsed["volumes"]["cifs_mount"]["driver_opts"]["type"], "cifs")
        self.assertEqual(parsed["volumes"]["cifs_mount"]["driver_opts"]["device"], "//server/share")

    def test_tmpfs_from_host_config(self):
        attrs = make_attrs(
            {"custom_net": {}},
            Tmpfs={"/tmp": "rw,size=100m,mode=1777", "/run": ""},
        )
        fake_client = FakeDockerClient(attrs, networks=[("custom_net", False)])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, _, _ = autocompose.generate("svc")

        self.assertEqual(cfile["svc"]["tmpfs"], ["/run", "/tmp:rw,size=100m,mode=1777"])

    def test_tmpfs_from_mounts(self):
        attrs = make_attrs(
            {"custom_net": {}},
            mounts=[
                {"Type": "tmpfs", "Destination": "/data", "RW": True},
                {"Type": "volume", "Name": "data-vol", "Destination": "/vol", "RW": True},
            ],
        )
        fake_client = FakeDockerClient(attrs, networks=[("custom_net", False)])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, _, _ = autocompose.generate("svc")

        self.assertEqual(cfile["svc"]["tmpfs"], ["/data"])
        self.assertEqual(cfile["svc"]["volumes"], ["data-vol:/vol"])

    def test_tmpfs_deduplicated_across_sources(self):
        attrs = make_attrs(
            {"custom_net": {}},
            mounts=[{"Type": "tmpfs", "Destination": "/tmp", "RW": True}],
            Tmpfs={"/tmp": "rw,size=100m"},
        )
        fake_client = FakeDockerClient(attrs, networks=[("custom_net", False)])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, _, _ = autocompose.generate("svc")

        self.assertEqual(cfile["svc"]["tmpfs"], ["/tmp:rw,size=100m"])

    def test_no_tmpfs_when_unset(self):
        attrs = make_attrs({"custom_net": {}})
        fake_client = FakeDockerClient(attrs, networks=[("custom_net", False)])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, _, _ = autocompose.generate("svc")

        self.assertNotIn("tmpfs", cfile["svc"])

    def test_network_info_uses_compose_keys(self):
        network = FakeNetwork("custom_net")
        network.name = "custom_net"
        network.attrs.update(
            {
                "Scope": "local",
                "Driver": "bridge",
                "EnableIPv6": True,
                "IPAM": {
                    "Driver": "default",
                    "Config": [
                        {
                            "Subnet": "172.28.0.0/16",
                            "IPRange": "172.28.5.0/24",
                            "Gateway": "172.28.5.254",
                            "AuxiliaryAddresses": {"router": "172.28.1.5"},
                        },
                        {"Subnet": "fd00::/64", "IPRange": "", "Gateway": "fd00::1"},
                    ],
                },
            }
        )
        fake_client = FakeDockerClient(make_attrs({}), networks=[])
        fake_client.networks.list = lambda: [network]
        fake_client.networks.get = lambda _name: network

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            networks = autocompose.generate_network_info()

        self.assertEqual(
            networks,
            {
                "custom_net": {
                    "name": "custom_net",
                    "driver": "bridge",
                    "enable_ipv6": True,
                    "internal": False,
                    "ipam": {
                        "driver": "default",
                        "config": [
                            {
                                "subnet": "172.28.0.0/16",
                                "ip_range": "172.28.5.0/24",
                                "gateway": "172.28.5.254",
                                "aux_addresses": {"router": "172.28.1.5"},
                            },
                            {"subnet": "fd00::/64", "gateway": "fd00::1"},
                        ],
                    },
                }
            },
        )


class RenderTests(unittest.TestCase):
    def render_to_string(self, struct, version=3, plain=False):
        args = SimpleNamespace(version=version, plain=plain)
        out = io.StringIO()
        with redirect_stdout(out):
            autocompose.render(struct, args, None, None)
        return out.getvalue()

    def test_entrypoint_and_command_numeric_values_render_as_strings(self):
        attrs = make_attrs({"bridge": {}})
        attrs["Config"]["Entrypoint"] = ["memcached", "-m", "256"]
        attrs["Config"]["Cmd"] = ["sleep", "1e3"]
        fake_client = FakeDockerClient(attrs, networks=[("bridge", False)])

        with patch("src.autocompose.docker.from_env", return_value=fake_client):
            cfile, c_networks, c_volumes = autocompose.generate("svc")

        rendered = self.render_to_string(cfile, version=3, plain=False)
        parsed = yaml.safe_load(rendered)
        entrypoint = parsed["services"]["svc"]["entrypoint"]
        command = parsed["services"]["svc"]["command"]

        self.assertEqual(entrypoint, ["memcached", "-m", "256"])
        self.assertEqual(command, ["sleep", "1e3"])
        self.assertTrue(all(isinstance(item, str) for item in entrypoint + command))
        self.assertIn('"256"', rendered)
        self.assertIn('"1e3"', rendered)

    def test_plain_mode_quotes_yaml12_numeric_strings(self):
        struct = {"svc": {"entrypoint": ["memcached", "-m", "256", "1e3", "0o17"]}}

        rendered = self.render_to_string(struct, version=3, plain=True)

        self.assertIn('"1e3"', rendered)
        self.assertIn('"0o17"', rendered)
        self.assertIn("- memcached", rendered)

    def test_version1_quotes_yaml12_numeric_strings(self):
        struct = {"svc": {"entrypoint": ["sleep", "1e3"]}}

        rendered = self.render_to_string(struct, version=1)

        self.assertIn('"1e3"', rendered)


if __name__ == "__main__":
    unittest.main()
