import re

from nginx import Url
from nginx_proxy import Host, ProxyConfigData
from nginx_proxy.BackendTarget import BackendTarget, InvalidHostConfiguration, NoHostConfiguration, UnreachableNetwork
from nginx_proxy.utils import split_url


def host_config_values(env_map: dict, prefix: str) -> list:
    """
    Collect the non-blank values of every environment variable starting with `prefix`.

    Shared with DockerEventListener so that both agree on what counts as a
    configured route; a blank value is a misconfiguration, not a route.
    """
    return [
        value.strip()
        for key, value in env_map.items()
        if key.startswith(prefix) and isinstance(value, str) and value.strip()
    ]


def _normalize_address(address):
    if not isinstance(address, str):
        return None
    address = address.strip()
    return address if address else None


def _default_external_port(schemes):
    if not schemes:
        return 80
    has_secure_scheme = "https" in schemes or "wss" in schemes
    has_insecure_scheme = "http" in schemes or "ws" in schemes
    return 443 if has_secure_scheme and not has_insecure_scheme else 80


# Upper bound of the X.509 common name, which ACME certificates set to the hostname.
CERTIFICATE_HOSTNAME_LIMIT = 64


def _hostname_exceeds_certificate_limit(hostname: str) -> bool:
    return bool(hostname) and len(hostname.rstrip(".")) > CERTIFICATE_HOSTNAME_LIMIT


def _validate_external_host(host: Host):
    # The 64 character limit for https hosts is not checked here: a certificate already on disk (a mounted
    # wildcard certificate, say) can cover a longer hostname. SslCertificateProcessor leaves out a long
    # host that no certificate covers, because ACME cannot issue one for it.
    if not Url.is_valid_hostname(host.hostname, allow_wildcard=True):
        raise InvalidHostConfiguration(host.hostname, "invalid hostname")


def _backend_log_identity(backend: BackendTarget) -> str:
    if backend.type == "service":
        return "Service Id: " + backend.id[:12]
    return f"{backend.type:>9}".title() + " Id: " + backend.id[:12]


def _parse_extra_directive(raw_directive: str):
    directive = raw_directive.strip()
    if not directive:
        return None, None
    assignment_match = re.fullmatch(r"([^\s=]+)\s*=\s*(.+)", directive)
    if assignment_match is not None:
        return assignment_match.group(1), assignment_match.group(2).strip()
    equal_index = directive.find("=")
    whitespace_match = re.search(r"\s", directive)
    if whitespace_match is not None and (equal_index == -1 or whitespace_match.start() < equal_index):
        key, value = re.split(r"\s+", directive, maxsplit=1)
        key = key.strip()
        value = value.strip()
        return (key, value if value else None) if key else (None, None)
    # Accept "key=value" shorthand when the first delimiter is "=".
    if equal_index != -1:
        key, value = directive.split("=", 1)
        key = key.strip()
        value = value.strip()
        if key:
            return key, value if value else None
    return directive, None


def process_virtual_hosts(backend: BackendTarget, known_networks: set) -> ProxyConfigData:
    """

    :param backend:
    :param known_networks: networks known to the nginx-proxy container
    :return:
    """
    hosts = ProxyConfigData()
    try:
        for host, location, proxied_backend, extras in host_generator(backend, known_networks=known_networks):
            websocket = "ws" in host.scheme or "wss" in host.scheme
            secured = "https" in host.scheme or "wss" in host.scheme
            http = "http" in host.scheme or "https" in host.scheme
            # it might return string if there's a error in processing
            if type(host) is not str:
                host.add_container(location, proxied_backend, websocket=websocket, http=http)
                if len(extras):
                    injections = []
                    for k, v in extras:
                        if v is None:
                            injections.append(k)
                        else:
                            injections.append(f"{k} {v}")
                    if injections:
                        # Preserve insertion order while avoiding duplicates from repeated hosts
                        deduped = list(dict.fromkeys(injections))
                        host.locations[location].update_extras(
                            {
                                "injected": deduped,
                                "injected_by_backend": {backend.id: deduped},
                            }
                        )
                hosts.add_host(host)
        print(
            "Valid configuration   ",
            _backend_log_identity(backend),
            backend.name,
            sep="\t",
        )
        return hosts
    except NoHostConfiguration:
        print(
            "No VIRTUAL_HOST       ",
            _backend_log_identity(backend),
            backend.name,
            sep="\t",
        )
    except UnreachableNetwork as e:
        log_label = "Service VIP not ready" if e.vip_not_ready else "Unreachable Network"
        print(
            f"{log_label:<22}",
            _backend_log_identity(backend),
            backend.name,
            "networks: " + ", ".join(list(e.network_names)),
            sep="\t",
        )
    except InvalidHostConfiguration as e:
        print(
            "Invalid VIRTUAL_HOST  ",
            _backend_log_identity(backend),
            backend.name,
            f"{e.hostname}: {e.reason}",
            sep="\t",
        )
    return hosts


def _parse_host_entry(entry_string: str):
    """

    :param entry_string:
    :return: (Host, str, BackendTarget, list of (directive, value))
    """
    configs = entry_string.split(";", 1)
    # A list, not a dict: directives such as allow, deny or proxy_set_header can repeat.
    extras = []
    if len(configs) > 1:
        entry_string = configs[0]
        for x in configs[1].split(";"):
            k, v = _parse_extra_directive(x)
            if k:
                extras.append((k, v))
    host_list = entry_string.strip().split("->")
    external, internal = host_list if len(host_list) == 2 else (host_list[0], "")
    external, internal = (split_url(external), split_url(internal))
    c = BackendTarget(
        None,
        scheme=list(internal["scheme"])[0] if len(internal["scheme"]) else "http",
        address=internal["host"] if internal["host"] else None,
        port=int(internal["port"]) if internal["port"] else None,
        path=internal["location"] if internal["location"] else "",
    )
    h = Host(
        external["host"] if external["host"] else None,
        # having https port on 80 will be detected later and used for redirection.
        int(external["port"]) if external["port"] else _default_external_port(external["scheme"]),
        scheme=external["scheme"] if external["scheme"] else {"http"},
    )
    return (h, external["location"] if external["location"] else "/", c, extras)


def host_generator(backend: BackendTarget, known_networks: set):
    """
    :param backend:
    :param known_networks:
    :return: (Host,str,Container,set)
    """
    env_map = backend.env

    # List all the environment variables with VIRTUAL_HOST and list them.
    virtual_hosts = host_config_values(env_map, "VIRTUAL_HOST")
    static_hosts = host_config_values(env_map, "STATIC_VIRTUAL_HOST")
    if len(virtual_hosts) == 0 and len(static_hosts) == 0:
        raise NoHostConfiguration()

    known_networks = set(known_networks)

    # We need a clean object to return that represents the target
    target_base = BackendTarget(
        backend.id,
        name=backend.name,
        env=backend.env,
        labels=backend.labels,
        backend_type=backend.type,
        backup=backend.backup,
    )
    has_common_network = False
    found_ip = None

    if hasattr(backend, "network_settings") and backend.network_settings:
        for name, detail in backend.network_settings.items():
            target_base.add_network(detail.get("NetworkID"))
            if detail.get("NetworkID") and detail.get("NetworkID") in known_networks:
                has_common_network = True
                found_ip = _normalize_address(detail.get("IPAddress"))
                # if detail["Aliases"] is not None: ...
                if found_ip:
                    break

    if not has_common_network:
        raise UnreachableNetwork(target_base.networks, backend_type=backend.type)

    for host_config in static_hosts:
        host, location, container_data, extras = _parse_host_entry(host_config)
        _validate_external_host(host)

        if container_data.address is None:
            print(
                f"ERROR: Invalid STATIC_VIRTUAL_HOST value: {host_config}. Missing or invalid destination. Expected format: 'host -> destination'"
            )
            continue

        if location and not location.endswith("/") and container_data.path and container_data.path.endswith("/"):
            location = location + "/"
        container_data.id = backend.id
        container_data.name = backend.name
        container_data.env = backend.env
        container_data.labels = backend.labels
        container_data.type = backend.type
        container_data.backup = backend.backup
        host.secured = "https" in host.scheme or "wss" in host.scheme or host.port == 443
        if host.port is None:
            host.port = 443 if host.secured else 80
        if container_data.port is None:
            container_data.port = 443 if ("https" in container_data.scheme or "wss" in container_data.scheme) else 80
        yield (host, location, container_data, extras)

    # STATIC_VIRTUAL_HOST names an explicit destination, so it never needs an
    # allocated VIP and is already yielded above. The shared-network check it still
    # goes through is inherited behaviour, not a reachability requirement.
    if len(virtual_hosts) == 0:
        return

    if not found_ip:
        # A shared network exists (checked above) but carries no usable address,
        # which for a swarm service means its VIP has not been allocated yet.
        raise UnreachableNetwork(
            target_base.networks,
            backend_type=backend.type,
            vip_not_ready=backend.type == "service",
        )

    override_ssl = False
    override_port = None
    if len(virtual_hosts) == 1:
        if "LETSENCRYPT_HOST" in env_map:
            override_ssl = True
        if "VIRTUAL_PORT" in env_map:
            override_port = env_map["VIRTUAL_PORT"]

    for host_config in virtual_hosts:
        host, location, container_data, extras = _parse_host_entry(host_config)
        _validate_external_host(host)
        # Protect double / in urls.
        if location and not location.endswith("/") and container_data.path and container_data.path.endswith("/"):
            location = location + "/"
        container_data.address = found_ip
        container_data.id = backend.id
        container_data.name = backend.name
        container_data.env = backend.env
        container_data.labels = backend.labels
        container_data.type = backend.type
        container_data.backup = backend.backup

        if container_data.port is None:
            if override_port:
                container_data.port = override_port
            elif hasattr(backend, "ports") and backend.ports and len(backend.ports) == 1:
                # backend.ports expected to be dict or list of ports
                # original: keys of dict
                container_data.port = int(list(backend.ports.keys())[0].split("/")[0])
            else:
                container_data.port = 80

        if override_ssl:
            if "ws" in host.scheme:
                host.scheme = {"wss", "https"}
                host.secured = True
            else:
                host.scheme = {
                    "https",
                }
            if host.port == 80:
                host.port = 443
        host.secured = "https" in host.scheme or host.port == 443
        yield (host, location, container_data, extras)
