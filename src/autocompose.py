#! /usr/bin/env python3
import argparse
import datetime
import re
import sys

from collections import OrderedDict

import docker
import pyaml
import yaml

pyaml.add_representer(bool,lambda s,o: s.represent_scalar('tag:yaml.org,2002:bool',['false','true'][o]))

# Scalars that a YAML 1.2 parser (such as the go-yaml parser used by
# `docker compose`) resolves to null, bool, int or float. PyYAML's resolver
# targets YAML 1.1 and leaves some of these (for example exponent floats like
# `1e3` or `0o` octal ints) unquoted, which makes docker compose reject
# entrypoint/command items with "must be a string" (issue #45).
YAML12_NON_STRING_RE = re.compile(
    r"^(?:"
    r"~|null|Null|NULL|"
    r"true|True|TRUE|false|False|FALSE|"
    r"[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+|"
    r"[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?|"
    r"[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)"
    r")$"
)


def represent_str(dumper, data):
    """Force quoting when a plain string would be retyped by a YAML 1.2 parser."""
    style = getattr(dumper, "pyaml_string_val_style", None)
    if not style:
        if "\n" in data[:-1]:
            style = "literal"
            for line in data.splitlines():
                if len(line) > dumper.best_width:
                    break
            else:
                style = "|"
        elif YAML12_NON_STRING_RE.match(data):
            style = '"'
    return yaml.representer.ScalarNode("tag:yaml.org,2002:str", data, style=style)


pyaml.add_representer(str, represent_str)
IGNORE_VALUES = [None, "", [], "null", {}, "default", 0, ",", "no"]

# docker network inspect names -> compose names. Compose rejects unknown keys.
IPAM_CONFIG_KEYS = {
    "Subnet": "subnet",
    "IPRange": "ip_range",
    "Gateway": "gateway",
    "AuxiliaryAddresses": "aux_addresses",
}


def format_compose_duration(value):
    if isinstance(value, int):
        return f"{value}ns"
    return value


def build_service_networks(network_settings, default_networks):
    custom_networks = {}

    for network_name, network_attributes in network_settings.items():
        if network_name in default_networks:
            continue

        network_values = {}
        aliases = network_attributes.get("Aliases")
        if aliases:
            network_values["aliases"] = aliases

        # Only emit requested (static) addresses from IPAMConfig. The
        # IPAddress field is the daemon-assigned address and is present
        # for dynamically assigned addresses too, so pinning it would
        # change behaviour for every container.
        ipam_config = network_attributes.get("IPAMConfig") or {}
        if ipam_config.get("IPv4Address"):
            network_values["ipv4_address"] = ipam_config["IPv4Address"]
        if ipam_config.get("IPv6Address"):
            network_values["ipv6_address"] = ipam_config["IPv6Address"]

        custom_networks[network_name] = network_values

    if not custom_networks:
        return None, set()

    has_network_config = any(network_values for network_values in custom_networks.values())
    if has_network_config:
        return custom_networks, set(custom_networks.keys())

    return sorted(custom_networks.keys()), set(custom_networks.keys())


def format_stop_timeout(value):
    # StopTimeout is a number of seconds, reported under Config in
    # docker inspect output. Compose wants a duration string for
    # stop_grace_period.
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return f"{int(value)}s"


def format_restart_policy(policy):
    # Compose takes the retry limit as a suffix: on-failure[:max-retries]
    name = policy.get("Name")
    max_retries = policy.get("MaximumRetryCount")
    if name == "on-failure" and max_retries:
        return f"{name}:{max_retries}"
    return name


def build_ulimits(ulimits):
    # docker inspect reports a list, compose wants a mapping by name.
    return {
        ulimit["Name"]: {"soft": ulimit["Soft"], "hard": ulimit["Hard"]}
        for ulimit in ulimits or []
    }


def build_deploy(host_config):
    # docker inspect reports bytes and billionths of a CPU, and 0 when there
    # is no limit. The deploy form is valid in both `docker compose` and
    # version 3 files.
    limits = {}
    nano_cpus = host_config.get("NanoCpus")
    if nano_cpus:
        limits["cpus"] = f"{nano_cpus / 1e9:.9f}".rstrip("0").rstrip(".")
    memory = host_config.get("Memory")
    if memory:
        limits["memory"] = f"{memory}b"
    if not limits:
        return None
    return {"resources": {"limits": limits}}


def build_volume_config(volume_attrs):
    # docker volume inspect reports the volume's driver and its options;
    # compose declares them as driver / driver_opts so a recreated volume
    # keeps them (e.g. a local CIFS volume, issue #56).
    values = {}

    driver = volume_attrs.get("Driver")
    if driver and driver != "local":
        values["driver"] = driver

    options = volume_attrs.get("Options")
    if options:
        values["driver_opts"] = dict(options)

    return values


def get_volume_config(client, name):
    try:
        attrs = client.volumes.get(name).attrs
    except docker.errors.NotFound:
        return {}
    return build_volume_config(attrs)


def build_healthcheck(config):
    healthcheck = config.get("Healthcheck")
    if not isinstance(healthcheck, dict):
        return None

    values = {}

    if healthcheck.get("Test") not in IGNORE_VALUES:
        values["test"] = healthcheck.get("Test")
    if healthcheck.get("Interval") not in IGNORE_VALUES:
        values["interval"] = format_compose_duration(healthcheck.get("Interval"))
    if healthcheck.get("Timeout") not in IGNORE_VALUES:
        values["timeout"] = format_compose_duration(healthcheck.get("Timeout"))
    if healthcheck.get("Retries") not in IGNORE_VALUES:
        values["retries"] = healthcheck.get("Retries")
    if healthcheck.get("StartPeriod") not in IGNORE_VALUES:
        values["start_period"] = format_compose_duration(healthcheck.get("StartPeriod"))

    return values


def shell_escape_string(input_string):
    # Currently known issues:
    # - Basic Auth strings (e.g. set via Træfik labels) contain $ characters, which must be doubled. See https://stackoverflow.com/a/40621373/5885325
    replaced_string = input_string
    for substitution in (
            ("$", "$$"),
    ):
        replaced_string = replaced_string.replace(substitution[0], substitution[1])
    return replaced_string


def shell_escape_command(command):
    # Compose would replace $VAR in these too, with the value on the machine it runs on.
    if isinstance(command, list):
        return [shell_escape_string(part) for part in command]
    return shell_escape_string(command)


def use_service_network_modes(services):
    # If the other container is in the same file, refer to its service, so
    # that compose starts it first.
    for service in services.values():
        kind, _, name = service.get("network_mode", "").partition(":")
        if kind == "container" and name in services:
            service["network_mode"] = "service:" + name


def get_client(context=None):
    # docker-py 7.2+ honours the active CLI context in from_env(),
    # and from_context() selects a named one explicitly. Note that
    # from_context() silently falls back to the default daemon when
    # the name is unknown, so validate the name first.
    if context:
        if docker.ContextAPI.get_context(context) is None:
            raise ValueError(f"Docker context not found: {context}")
        return docker.from_context(context)
    return docker.from_env()


def list_container_names(context=None):
    c = get_client(context)
    return [container.name for container in c.containers.list(all=True)]


def list_network_names(context=None):
    c = get_client(context)
    return [network.name for network in c.networks.list()]


def generate_network_info(context=None):
    networks = {}

    for network_name in list_network_names(context):
        connection = get_client(context)
        network_attributes = connection.networks.get(network_name).attrs

        values = {
            "name": network_attributes.get("Name"),
            "driver": network_attributes.get("Driver", None),
            "enable_ipv6": network_attributes.get("EnableIPv6", False),
            "internal": network_attributes.get("Internal", False),
            "ipam": {
                "driver": network_attributes.get("IPAM", {}).get("Driver", "default"),
                "config": [
                    {IPAM_CONFIG_KEYS[key]: value for key, value in config.items() if key in IPAM_CONFIG_KEYS and value}
                    for config in network_attributes.get("IPAM", {}).get("Config", []) or []
                ],
            },
        }

        networks[network_name] = {key: value for key, value in values.items()}

    return networks


def main():
    parser = argparse.ArgumentParser(
        description="Generate docker-compose yaml definition from running container.",
    )
    parser.add_argument(
        "-a",
        "--all",
        action="store_true",
        help="Include all active containers",
    )
    parser.add_argument(
        "-v",
        "--version",
        type=int,
        default=3,
        help="Compose file version (1 or 3)",
    )
    parser.add_argument(
        "cnames",
        nargs="*",
        type=str,
        help="The name of the container to process.",
    )
    parser.add_argument(
        "-c",
        "--createvolumes",
        action="store_true",
        help="Create new volumes instead of reusing existing ones",
    )
    parser.add_argument(
        "-f",
        "--filter",
        type=str,
        help="Filter containers by regex",
    )
    parser.add_argument(
        "-p",
        "--plain",
        action="store_true",
        help="Use plain (non-quoted) strings where possible",
    )
    parser.add_argument(
        "--context",
        type=str,
        default=None,
        help="Docker context to use (default: the active context, as resolved by the Docker CLI)",
    )
    args = parser.parse_args()

    container_names = args.cnames

    if args.all:
        container_names.extend(list_container_names(args.context))

    if args.filter:
        cfilter = re.compile(args.filter)
        container_names = [c for c in container_names if cfilter.search(c)]

    struct = {}
    networks = {}
    volumes = {}
    containers = {}

    for cname in container_names:
        cfile, c_networks, c_volumes = generate(cname, createvolumes=args.createvolumes, context=args.context)

        struct.update(cfile)

        if not c_networks == None:
            networks.update(c_networks)
        if not c_volumes == None:
            volumes.update(c_volumes)

    use_service_network_modes(struct)

    # moving the networks = None statements outside of the for loop. Otherwise any container could reset it.
    if len(networks) == 0:
        networks = None
    if len(volumes) == 0:
        volumes = None

    if args.all:
        host_networks = generate_network_info(args.context)
        networks = host_networks

    render(struct, args, networks, volumes)


def render(struct, args, networks, volumes):
    # Render yaml file
    if args.version == 1:
        pyaml.p(OrderedDict(struct))
    else:
        ans = {"version": '3.6', "services": struct}

        if networks is not None:
            ans["networks"] = networks

        if volumes is not None:
            ans["volumes"] = volumes

        dump_kwargs = {}

        if not args.plain:
            dump_kwargs["string_val_style"] = '"'

        pyaml.p(OrderedDict(ans), **dump_kwargs)


def generate(cname, createvolumes=False, context=None):
    c = get_client(context)

    try:
        cid = [x.short_id for x in c.containers.list(all=True) if cname == x.name or x.short_id in cname][0]
    except IndexError:
        print("That container is not available.", file=sys.stderr)
        sys.exit(1)

    cattrs = c.containers.get(cid).attrs

    # Build yaml dict structure

    cfile = {}
    cfile[cattrs.get("Name")[1:]] = {}
    ct = cfile[cattrs.get("Name")[1:]]

    default_networks = ["bridge", "host", "none"]
    network_settings = cattrs.get("NetworkSettings", {}).get("Networks", {})
    service_networks, attached_network_names = build_service_networks(network_settings, default_networks)

    values = {
        "cap_add": cattrs.get("HostConfig", {}).get("CapAdd", None),
        "cap_drop": cattrs.get("HostConfig", {}).get("CapDrop", None),
        "cgroup_parent": cattrs.get("HostConfig", {}).get("CgroupParent", None),
        "container_name": cattrs.get("Name")[1:],
        "deploy": build_deploy(cattrs.get("HostConfig", {})),
        "devices": [],
        "dns": cattrs.get("HostConfig", {}).get("Dns", None),
        "dns_search": cattrs.get("HostConfig", {}).get("DnsSearch", None),
        "environment": cattrs.get("Config", {}).get("Env", None),
        "extra_hosts": cattrs.get("HostConfig", {}).get("ExtraHosts", None),
        "image": cattrs.get("Config", {}).get("Image", None),
        "labels": cattrs.get("Config", {}).get("Labels", {}),
        "links": cattrs.get("HostConfig", {}).get("Links"),
        #'log_driver': cattrs.get('HostConfig']['LogConfig']['Type'],
        #'log_opt': cattrs.get('HostConfig']['LogConfig']['Config'],
        "logging": {
            "driver": cattrs.get("HostConfig", {}).get("LogConfig", {}).get("Type", None),
            "options": cattrs.get("HostConfig", {}).get("LogConfig", {}).get("Config", None),
        },
        "networks": service_networks,
        "healthcheck": build_healthcheck(cattrs.get("Config", {})),
        "security_opt": cattrs.get("HostConfig", {}).get("SecurityOpt"),
        "ulimits": build_ulimits(cattrs.get("HostConfig", {}).get("Ulimits")),
        # the line below would not handle type bind
        #        'volumes': [f'{m["Name"]}:{m["Destination"]}' for m in cattrs.get('Mounts'] if m['Type'] == 'volume'],
        "mounts": cattrs.get("Mounts"),  # this could be moved outside of the dict. will only use it for generate
        "volume_driver": cattrs.get("HostConfig", {}).get("VolumeDriver", None),
        "volumes_from": cattrs.get("HostConfig", {}).get("VolumesFrom", None),
        "entrypoint": cattrs.get("Config", {}).get("Entrypoint", None),
        "user": cattrs.get("Config", {}).get("User", None),
        "working_dir": cattrs.get("Config", {}).get("WorkingDir", None),
        "domainname": cattrs.get("Config", {}).get("Domainname", None),
        "hostname": cattrs.get("Config", {}).get("Hostname", None),
        "ipc": cattrs.get("HostConfig", {}).get("IpcMode", None),
        "mac_address": cattrs.get("NetworkSettings", {}).get(
            "MacAddress"
        ) or next(
            (
                net.get("MacAddress")
                for net in cattrs.get("NetworkSettings", {}).get("Networks", {}).values()
                if net.get("MacAddress")
            ),
            None,
        ),
        "privileged": cattrs.get("HostConfig", {}).get("Privileged", None),
        "restart": format_restart_policy(cattrs.get("HostConfig", {}).get("RestartPolicy", {})),
        "read_only": cattrs.get("HostConfig", {}).get("ReadonlyRootfs", None),
        "shm_size": cattrs.get("HostConfig", {}).get("ShmSize", None),
        "stdin_open": cattrs.get("Config", {}).get("OpenStdin", None),
        "stop_grace_period": format_stop_timeout(
            cattrs.get("Config", {}).get("StopTimeout", cattrs.get("HostConfig", {}).get("StopTimeout"))
        ),
        "sysctls": cattrs.get("HostConfig", {}).get("Sysctls", None),
        "tty": cattrs.get("Config", {}).get("Tty", None),
    }

    # Populate devices key if device values are present
    if cattrs.get("HostConfig", {}).get("Devices"):
        values["devices"] = [
            x["PathOnHost"] + ":" + x["PathInContainer"] for x in cattrs.get("HostConfig", {}).get("Devices")
        ]

    networks = {}
    if not attached_network_names:
        del values["networks"]

        if len(network_settings.keys()) > 0:
            assumed_default_network = list(network_settings.keys())[0]
            values["network_mode"] = assumed_default_network
            networks = None
    else:
        networklist = c.networks.list()
        for network in networklist:
            if network.attrs["Name"] in attached_network_names:
                networks[network.attrs["Name"]] = {
                    "external": (not network.attrs["Internal"]),
                    "name": network.attrs["Name"],
                }
    #     volumes = {}
    #     if values['volumes'] is not None:
    #         for volume in values['volumes']:
    #             volume_name = volume.split(':')[0]
    #             volumes[volume_name] = {'external': True}
    #     else:
    #         volumes = None

    # handles both the returned values['volumes'] (in c_file) and volumes for both, the bind and volume types
    # also includes the read only option
    volumes = {}
    mountpoints = []
    if values["mounts"] is not None:
        for mount in values["mounts"]:
            destination = mount["Destination"]
            if not mount["RW"]:
                destination = destination + ":ro"
            if mount["Type"] == "volume":
                mountpoints.append(mount["Name"] + ":" + destination)
                # Reuse the existing volume, or with --createvolumes let compose
                # create one. Either way it must be declared.
                if createvolumes:
                    volumes[mount["Name"]] = get_volume_config(c, mount["Name"])
                else:
                    volumes[mount["Name"]] = {"external": True}
            elif mount["Type"] == "bind":
                # Compose short syntax has no propagation option, so
                # bind mounts with a non-default propagation mode need
                # the long form (e.g. a `:shared` mount from #58).
                propagation = mount.get("Propagation")
                if propagation and propagation != "private":
                    mount_entry = {
                        "type": "bind",
                        "source": mount["Source"],
                        "target": mount["Destination"],
                        "bind": {"propagation": propagation},
                    }
                    if not mount.get("RW", True):
                        mount_entry["read_only"] = True
                    mountpoints.append(mount_entry)
                else:
                    mountpoints.append(mount["Source"] + ":" + destination)
        values["volumes"] = sorted(
            mountpoints,
            key=lambda item: item["source"] + ":" + item["target"] if isinstance(item, dict) else item,
        )
    if len(volumes) == 0:
        volumes = None

    # tmpfs mounts are reported in two places depending on how they
    # were created: --tmpfs lands in HostConfig.Tmpfs (and not in
    # Mounts at all), while --mount type=tmpfs appears in Mounts.
    # Emit both as compose `tmpfs` entries, deduplicated by target.
    tmpfs_entries = {}
    for path, options in (cattrs.get("HostConfig", {}).get("Tmpfs") or {}).items():
        tmpfs_entries[path] = f"{path}:{options}" if options else path
    for mount in values.get("mounts") or []:
        if mount.get("Type") == "tmpfs" and mount["Destination"] not in tmpfs_entries:
            tmpfs_entries[mount["Destination"]] = mount["Destination"]
    if tmpfs_entries:
        values["tmpfs"] = sorted(tmpfs_entries.values())

    values["mounts"] = None  # remove this temporary data from the returned data

    # Check for command and add it if present.
    if cattrs.get("Config", {}).get("Cmd") is not None:
        values["command"] = cattrs.get("Config", {}).get("Cmd")

    # Check for exposed/bound ports and add them if needed.
    try:
        expose_value = list(cattrs.get("Config", {}).get("ExposedPorts", {}).keys())
        ports_value = [
            cattrs.get("HostConfig", {}).get("PortBindings", {})[key][0]["HostIp"]
            + ":"
            + cattrs.get("HostConfig", {}).get("PortBindings", {})[key][0]["HostPort"]
            + ":"
            + key
            for key in cattrs.get("HostConfig", {}).get("PortBindings")
        ]

        # If bound ports found, don't use the 'expose' value.
        if ports_value not in IGNORE_VALUES:
            for index, port in enumerate(ports_value):
                if port[0] == ":":
                    ports_value[index] = port[1:]

            values["ports"] = ports_value
        else:
            values["expose"] = expose_value

    except (KeyError, TypeError):
        # No ports exposed/bound. Continue without them.
        ports = None
    
    # A container that shares another one's network (e.g. behind a VPN) has no
    # networks of its own, only HostConfig.NetworkMode.
    network_mode = cattrs.get("HostConfig", {}).get("NetworkMode") or ""
    if network_mode.startswith("container:"):
        target = network_mode[len("container:"):]
        try:
            target = c.containers.get(target).attrs["Name"][1:]
        except docker.errors.NotFound:
            pass
        values["network_mode"] = "container:" + target
        # Docker rejects these together with a shared network.
        values["hostname"] = values["mac_address"] = values["expose"] = None

    # fixup strings in labels, env and commands
    if values["labels"] is not None:
        for label_key, label_value in values["labels"].items():
            values["labels"][label_key] = shell_escape_string(label_value)
    if values["environment"] is not None:
        for idx, env_variable in enumerate(values["environment"]):
            values["environment"][idx] = shell_escape_string(env_variable)

    for key in ("entrypoint", "command"):
        if values.get(key):
            values[key] = shell_escape_command(values[key])
    if values["healthcheck"] and values["healthcheck"].get("test"):
        values["healthcheck"]["test"] = shell_escape_command(values["healthcheck"]["test"])

    # Iterate through values to finish building yaml dict.
    for key in values:
        value = values[key]
        if value not in IGNORE_VALUES:
            ct[key] = value

    return cfile, networks, volumes


if __name__ == "__main__":
    main()
