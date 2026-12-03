import time
import pytest
from unittest.mock import MagicMock
from nginx_proxy.BackendTarget import BackendTarget
from nginx_proxy.pre_processors.virtual_host_processor import (
    host_generator,
    process_virtual_hosts,
    _parse_host_entry,
)
from nginx_proxy.ProxyConfigData import ProxyConfigData


class TestBackendTarget:
    def test_backend_target_init_defaults(self):
        bt = BackendTarget(id="123")
        assert bt.id == "123"
        assert bt.scheme == "http"
        assert bt.env == {}
        assert bt.labels == {}
        assert bt.network_settings == {}
        assert bt.ports == {}
        assert bt.backup is False

    def test_backend_target_from_container(self):
        container = MagicMock()
        container.id = "abc123456789"
        container.attrs = {
            "Name": "/test-container",
            "Config": {"Env": ["VIRTUAL_HOST=example.com", "FOO=bar"], "Labels": {"com.example.label": "value"}},
            "NetworkSettings": {
                "Networks": {"net1": {"NetworkID": "net1-id", "IPAddress": "172.18.0.2"}},
                "Ports": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "32768"}]},
            },
        }

        bt = BackendTarget.from_container(container)

        assert bt.id == "abc123456789"
        assert bt.name == "test-container"
        assert bt.env["VIRTUAL_HOST"] == "example.com"
        assert bt.env["FOO"] == "bar"
        assert bt.labels["com.example.label"] == "value"
        assert bt.network_settings["net1"]["NetworkID"] == "net1-id"
        assert bt.network_settings["net1"]["IPAddress"] == "172.18.0.2"
        assert "80/tcp" in bt.ports


class TestBackendTargetFromService:
    def test_from_service(self):
        service = MagicMock()
        service.id = "service123"
        service.attrs = {
            "Spec": {
                "Name": "my-web-service",
                "Labels": {"com.example.foo": "bar"},
                "TaskTemplate": {"ContainerSpec": {"Env": ["VIRTUAL_HOST=web.service.local", "DB_HOST=db.local"]}},
            },
            "Endpoint": {
                "Ports": [{"Protocol": "tcp", "TargetPort": 80, "PublishedPort": 8080}],
                "VirtualIPs": [
                    {"NetworkID": "net1", "Addr": "10.0.0.5/24"},
                    {"NetworkID": "net2", "Addr": "192.168.1.5/24"},
                ],
            },
        }

        bt = BackendTarget.from_service(service)

        assert bt.id == "service123"
        assert bt.name == "my-web-service"
        assert bt.type == "service"
        assert bt.env["VIRTUAL_HOST"] == "web.service.local"
        assert bt.labels["com.example.foo"] == "bar"
        assert "net1" in bt.network_settings
        assert bt.network_settings["net1"]["IPAddress"] == "10.0.0.5"
        assert "80/tcp" in bt.ports

    def test_from_service_preserves_network_attachment_before_vip_is_allocated(self):
        service = MagicMock()
        service.id = "service-pending-vip"
        service.attrs = {
            "Spec": {
                "Name": "pending-vip-service",
                "TaskTemplate": {
                    "ContainerSpec": {"Env": ["VIRTUAL_HOST=pending.example.com"]},
                    "Networks": [{"Target": "frontend-id"}],
                },
            },
            "Endpoint": {"VirtualIPs": []},
        }

        bt = BackendTarget.from_service(service)

        assert bt.network_settings == {"frontend-id": {"NetworkID": "frontend-id", "IPAddress": ""}}

    def test_from_service_prefers_allocated_vip_over_pending_attachment(self):
        service = MagicMock()
        service.id = "service-mixed-vip"
        service.attrs = {
            "Spec": {
                "Name": "mixed-vip-service",
                "TaskTemplate": {
                    "ContainerSpec": {"Env": ["VIRTUAL_HOST=mixed.example.com"]},
                    "Networks": [{"Target": "pending-id"}, {"Target": "frontend-id"}],
                },
            },
            "Endpoint": {"VirtualIPs": [{"NetworkID": "frontend-id", "Addr": "10.0.0.7/16"}]},
        }

        bt = BackendTarget.from_service(service)

        assert bt.network_settings["frontend-id"]["IPAddress"] == "10.0.0.7"
        assert bt.network_settings["pending-id"]["IPAddress"] == ""


class TestVirtualHostProcessorWithBackendTarget:
    def test_host_generator_with_backend_target(self):
        # Create a backend target manually (simulating what DockerEventListener might do for Swarm)
        bt = BackendTarget(
            id="swarm-service-id",
            name="my-service",
            env={"VIRTUAL_HOST": "service.local"},
            network_settings={"my-net": {"NetworkID": "net-id-1", "IPAddress": "10.0.0.5"}},
        )

        known_networks = {"net-id-1"}

        # We need to mock the fact that the backend is on a reachable network
        # The logic in virtual_host_processor checks backend networks against known_networks
        # But wait, add_network logic happens inside host_generator (which we are testing)?
        # Yes, host_generator calls backend.add_network() based on its network_settings.

        # Original code assumed container.attrs["NetworkSettings"]["Networks"]
        # My updated code uses backend.network_settings

        generator = host_generator(bt, known_networks=known_networks)

        results = list(generator)
        assert len(results) == 1

        host, location, backend_data, extras = results[0]

        assert host.hostname == "service.local"
        assert backend_data.id == "swarm-service-id"
        assert backend_data.address == "10.0.0.5"  # Should be picked up from network settings

    def test_process_virtual_hosts_integration(self):
        bt = BackendTarget(
            id="integration-id",
            name="integration-test",
            env={"VIRTUAL_HOST": "int.test", "VIRTUAL_PORT": "8080"},
            network_settings={"int-net": {"NetworkID": "int-net-id", "IPAddress": "10.0.0.99"}},
        )
        known_networks = {"int-net-id"}

        config_data = process_virtual_hosts(bt, known_networks)

        assert isinstance(config_data, ProxyConfigData)
        hosts = list(config_data.host_list())
        assert len(hosts) == 1
        assert hosts[0].hostname == "int.test"

    def test_process_virtual_hosts_logs_swarm_task_backend_as_container(self, capsys):
        bt = BackendTarget(
            id="swarm-task-container-id",
            name="service.1.task-id",
            env={"VIRTUAL_HOST": "task.test"},
            labels={"com.docker.swarm.service.id": "service-id"},
            network_settings={"int-net": {"NetworkID": "int-net-id", "IPAddress": "10.0.0.99"}},
            backend_type="container",
        )

        config_data = process_virtual_hosts(bt, {"int-net-id"})

        assert len(list(config_data.host_list())) == 1
        output = capsys.readouterr().out
        assert "Container Id: swarm-task-" in output
        assert "Service Id:" not in output

    def test_process_virtual_hosts_preserves_service_backend_type(self):
        bt = BackendTarget(
            id="service-id",
            name="service-test",
            env={"VIRTUAL_HOST": "svc.test -> :8080"},
            network_settings={"int-net": {"NetworkID": "int-net-id", "IPAddress": "10.0.0.10"}},
            backend_type="service",
        )
        known_networks = {"int-net-id"}

        config_data = process_virtual_hosts(bt, known_networks)

        hosts = list(config_data.host_list())
        backend = hosts[0].locations["/"].backends[0]
        assert backend.type == "service"

    def test_duplicate_injected_directives_choose_largest_body_size_and_warn(self, capsys):
        known_networks = {"shared-net-id"}

        backends = [
            BackendTarget(
                id="dup-one",
                name="dup-one",
                env={"VIRTUAL_HOST": "dup.example.com; client_max_body_size 200M;"},
                network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.11"}},
            ),
            BackendTarget(
                id="dup-two",
                name="dup-two",
                env={"VIRTUAL_HOST": "dup.example.com; client_max_body_size 200M;proxy_read_timeout 100;"},
                network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.12"}},
            ),
            BackendTarget(
                id="dup-three",
                name="dup-three",
                env={"VIRTUAL_HOST": "dup.example.com; client_max_body_size 400M"},
                network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.12"}},
            ),
        ]

        aggregated = ProxyConfigData()
        for backend in backends:
            config = process_virtual_hosts(backend, known_networks)
            for host in config.host_list():
                aggregated.add_host(host)
        time.sleep(1)  # Allow any async processing (if any) to complete
        host = aggregated.getHost("dup.example.com")
        injections = host.locations["/"].extras.get("injected", [])
        output = capsys.readouterr().out
        assert "client_max_body_size 400M" in injections
        assert "client_max_body_size 200M" not in injections
        assert injections.count("client_max_body_size 400M") == 1
        assert "proxy_read_timeout 100" in injections
        assert "key=client_max_body_size" in output
        assert "existing_backend=dup-one" in output
        assert "incoming_backend=dup-three" in output
        assert "chosen_value=400M" in output

    def test_zero_client_max_body_size_wins_as_unlimited(self, capsys):
        known_networks = {"shared-net-id"}
        backends = [
            BackendTarget(
                id="limited",
                name="limited",
                env={"VIRTUAL_HOST": "unlimited.example.com; client_max_body_size 200M"},
                network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.11"}},
            ),
            BackendTarget(
                id="unlimited",
                name="unlimited",
                env={"VIRTUAL_HOST": "unlimited.example.com; client_max_body_size 0"},
                network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.12"}},
            ),
        ]

        aggregated = ProxyConfigData()
        for backend in backends:
            config = process_virtual_hosts(backend, known_networks)
            for host in config.host_list():
                aggregated.add_host(host)

        host = aggregated.getHost("unlimited.example.com")
        injections = host.locations["/"].extras.get("injected", [])
        output = capsys.readouterr().out
        assert "client_max_body_size 0" in injections
        assert "client_max_body_size 200M" not in injections
        assert "key=client_max_body_size" in output
        assert "chosen_value=0" in output

    def test_same_value_duplicate_injected_directives_dedupe_without_warning(self, capsys):
        known_networks = {"shared-net-id"}
        backends = [
            BackendTarget(
                id="same-one",
                name="same-one",
                env={"VIRTUAL_HOST": "same.example.com; client_max_body_size 200M;"},
                network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.11"}},
            ),
            BackendTarget(
                id="same-two",
                name="same-two",
                env={"VIRTUAL_HOST": "same.example.com; client_max_body_size 200M;"},
                network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.12"}},
            ),
        ]

        aggregated = ProxyConfigData()
        for backend in backends:
            config = process_virtual_hosts(backend, known_networks)
            for host in config.host_list():
                aggregated.add_host(host)

        host = aggregated.getHost("same.example.com")
        injections = host.locations["/"].extras.get("injected", [])
        output = capsys.readouterr().out
        assert injections == ["client_max_body_size 200M"]
        assert "Conflicting nginx location directive" not in output

    def test_duplicate_proxy_timeouts_choose_largest_value(self, capsys):
        known_networks = {"shared-net-id"}
        backends = [
            BackendTarget(
                id="timeout-one",
                name="timeout-one",
                env={"VIRTUAL_HOST": "timeout.example.com; proxy_read_timeout 120s; proxy_send_timeout 1m"},
                network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.11"}},
            ),
            BackendTarget(
                id="timeout-two",
                name="timeout-two",
                env={
                    "VIRTUAL_HOST": (
                        "timeout.example.com; proxy_read_timeout 300s; "
                        "proxy_send_timeout 30s; proxy_connect_timeout 1m"
                    )
                },
                network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.12"}},
            ),
            BackendTarget(
                id="timeout-three",
                name="timeout-three",
                env={"VIRTUAL_HOST": "timeout.example.com; proxy_read_timeout 3000s; proxy_connect_timeout 2m"},
                network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.13"}},
            ),
        ]

        aggregated = ProxyConfigData()
        for backend in backends:
            config = process_virtual_hosts(backend, known_networks)
            for host in config.host_list():
                aggregated.add_host(host)

        host = aggregated.getHost("timeout.example.com")
        injections = host.locations["/"].extras.get("injected", [])
        output = capsys.readouterr().out
        assert "proxy_read_timeout 3000s" in injections
        assert "proxy_read_timeout 120s" not in injections
        assert "proxy_read_timeout 300s" not in injections
        assert "proxy_send_timeout 1m" in injections
        assert "proxy_send_timeout 30s" not in injections
        assert "proxy_connect_timeout 2m" in injections
        assert "proxy_connect_timeout 1m" not in injections
        assert "key=proxy_read_timeout" in output
        assert "key=proxy_send_timeout" in output
        assert "key=proxy_connect_timeout" in output

    def test_unknown_duplicate_injected_directives_are_preserved_without_warning(self, capsys):
        known_networks = {"shared-net-id"}
        backends = [
            BackendTarget(
                id="custom-one",
                name="custom-one",
                env={"VIRTUAL_HOST": "custom.example.com; custom_directive first"},
                network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.11"}},
            ),
            BackendTarget(
                id="custom-two",
                name="custom-two",
                env={"VIRTUAL_HOST": "custom.example.com; custom_directive second"},
                network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.12"}},
            ),
        ]

        aggregated = ProxyConfigData()
        for backend in backends:
            config = process_virtual_hosts(backend, known_networks)
            for host in config.host_list():
                aggregated.add_host(host)

        host = aggregated.getHost("custom.example.com")
        injections = host.locations["/"].extras.get("injected", [])
        output = capsys.readouterr().out
        assert "custom_directive first" in injections
        assert "custom_directive second" in injections
        assert "key=custom_directive" not in output

    def test_repeatable_injected_directives_are_preserved(self, capsys):
        known_networks = {"shared-net-id"}
        backends = [
            BackendTarget(
                id="header-one",
                name="header-one",
                env={"VIRTUAL_HOST": "headers.example.com; proxy_set_header X-One one"},
                network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.11"}},
            ),
            BackendTarget(
                id="header-two",
                name="header-two",
                env={"VIRTUAL_HOST": "headers.example.com; proxy_set_header X-Two two"},
                network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.12"}},
            ),
        ]

        aggregated = ProxyConfigData()
        for backend in backends:
            config = process_virtual_hosts(backend, known_networks)
            for host in config.host_list():
                aggregated.add_host(host)

        host = aggregated.getHost("headers.example.com")
        injections = host.locations["/"].extras.get("injected", [])
        output = capsys.readouterr().out
        assert "proxy_set_header X-One one" in injections
        assert "proxy_set_header X-Two two" in injections
        assert "key=proxy_set_header" not in output

    def test_repeated_directives_in_one_virtual_host_are_preserved_in_order(self):
        backend = BackendTarget(
            id="acl-one",
            name="acl-one",
            env={
                "VIRTUAL_HOST": "acl.example.com; allow 172.31.0.0/16; allow 10.0.0.0/8; deny all;"
                " client_max_body_size 1m; client_max_body_size 5m"
            },
            network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.11"}},
        )

        config = process_virtual_hosts(backend, {"shared-net-id"})
        injections = config.getHost("acl.example.com").locations["/"].extras.get("injected", [])
        assert injections[:3] == ["allow 172.31.0.0/16", "allow 10.0.0.0/8", "deny all"]
        assert "client_max_body_size 5m" in injections
        assert "client_max_body_size 1m" not in injections

    def test_process_virtual_hosts_no_virtual_host(self):
        bt = BackendTarget(
            id="no-host-id",
            name="no-host-test",
            env={},
            network_settings={"int-net": {"NetworkID": "int-net-id", "IPAddress": "10.0.0.99"}},
        )
        known_networks = {"int-net-id"}

        config_data = process_virtual_hosts(bt, known_networks)
        assert len(list(config_data.host_list())) == 0

    def test_process_static_virtual_host_requires_shared_docker_network(self):
        bt = BackendTarget(
            id="static-host-id",
            name="static-host-test",
            env={"STATIC_VIRTUAL_HOST": "static.example.com -> http://192.0.2.10:8080"},
            network_settings={},
            backend_type="service",
        )

        config_data = process_virtual_hosts(bt, {"frontend-id"})

        assert len(list(config_data.host_list())) == 0

    def test_process_static_virtual_host_does_not_require_vip_on_shared_network(self):
        bt = BackendTarget(
            id="static-host-id",
            name="static-host-test",
            env={"STATIC_VIRTUAL_HOST": "static.example.com -> http://192.0.2.10:8080"},
            network_settings={"frontend": {"NetworkID": "frontend-id", "IPAddress": ""}},
            backend_type="service",
        )

        config_data = process_virtual_hosts(bt, {"frontend-id"})

        hosts = list(config_data.host_list())
        assert len(hosts) == 1
        proxied_backend = hosts[0].locations["/"].backends[0]
        assert proxied_backend.address == "192.0.2.10"
        assert proxied_backend.port == 8080

    def test_process_mixed_hosts_keeps_static_route_while_service_vip_is_pending(self):
        bt = BackendTarget(
            id="mixed-host-id",
            name="mixed-host-test",
            env={
                "STATIC_VIRTUAL_HOST": "static.example.com -> http://192.0.2.10:8080",
                "VIRTUAL_HOST": "dynamic.example.com",
            },
            network_settings={"frontend": {"NetworkID": "frontend-id", "IPAddress": ""}},
            backend_type="service",
        )

        config_data = process_virtual_hosts(bt, {"frontend-id"})

        hosts = list(config_data.host_list())
        assert [host.hostname for host in hosts] == ["static.example.com"]

    def test_blank_virtual_host_is_treated_as_unconfigured(self, capsys):
        """A blank VIRTUAL_HOST is a misconfiguration, not a route awaiting a VIP."""
        bt = BackendTarget(
            id="blank-host-id",
            name="blank-host-test",
            env={"VIRTUAL_HOST": "  "},
            network_settings={"frontend": {"NetworkID": "frontend-id", "IPAddress": ""}},
            backend_type="service",
        )

        config_data = process_virtual_hosts(bt, {"frontend-id"})

        assert len(list(config_data.host_list())) == 0
        assert "No VIRTUAL_HOST" in capsys.readouterr().out

    def test_virtual_host_value_is_stripped(self):
        bt = BackendTarget(
            id="padded-host-id",
            name="padded-host-test",
            env={"VIRTUAL_HOST": "  padded.example.com  "},
            network_settings={"my-net": {"NetworkID": "my-net-id", "IPAddress": "10.0.0.12"}},
        )

        config_data = process_virtual_hosts(bt, {"my-net-id"})

        hosts = list(config_data.host_list())
        assert [host.hostname for host in hosts] == ["padded.example.com"]

    def test_process_virtual_hosts_unreachable_network(self):
        bt = BackendTarget(
            id="unreachable-id",
            name="unreachable-test",
            env={"VIRTUAL_HOST": "unreachable.test"},
            network_settings={"other-net": {"NetworkID": "other-net-id", "IPAddress": "10.0.0.98"}},
        )
        known_networks = {"my-net-id"}

        config_data = process_virtual_hosts(bt, known_networks)
        assert len(list(config_data.host_list())) == 0

    def test_process_virtual_hosts_ignores_blank_ip_on_reachable_network(self):
        bt = BackendTarget(
            id="blank-ip-id",
            name="blank-ip-test",
            env={"VIRTUAL_HOST": "blank-ip.test"},
            network_settings={"my-net": {"NetworkID": "my-net-id", "IPAddress": ""}},
        )
        known_networks = {"my-net-id"}

        config_data = process_virtual_hosts(bt, known_networks)
        assert len(list(config_data.host_list())) == 0

    def test_process_virtual_hosts_logs_service_vip_not_ready_for_blank_service_ip(self, capsys):
        bt = BackendTarget(
            id="service-blank-ip-id",
            name="service-blank-ip-test",
            env={"VIRTUAL_HOST": "blank-service-ip.test"},
            network_settings={"my-net": {"NetworkID": "my-net-id", "IPAddress": ""}},
            backend_type="service",
        )

        config_data = process_virtual_hosts(bt, {"my-net-id"})

        assert len(list(config_data.host_list())) == 0
        output = capsys.readouterr().out
        assert "Service VIP not ready" in output
        assert "Unreachable Network" not in output

    def test_process_virtual_hosts_uses_next_network_when_first_ip_blank(self):
        bt = BackendTarget(
            id="fallback-ip-id",
            name="fallback-ip-test",
            env={"VIRTUAL_HOST": "fallback-ip.test"},
            network_settings={
                "first": {"NetworkID": "my-net-id", "IPAddress": "   "},
                "second": {"NetworkID": "my-net-id", "IPAddress": "10.0.0.12"},
            },
        )
        known_networks = {"my-net-id"}

        config_data = process_virtual_hosts(bt, known_networks)
        hosts = list(config_data.host_list())
        assert len(hosts) == 1
        location = hosts[0].locations["/"]
        backend = location.backends[0]
        assert backend.address == "10.0.0.12"

    def test_https_virtual_host_longer_than_64_chars_is_left_to_ssl_processor(self):
        # A certificate on disk (a wildcard, say) may cover it; SslCertificateProcessor decides.
        long_hostname = f"{'a' * 55}.example.com"
        assert len(long_hostname) > 64
        bt = BackendTarget(
            id="long-https-id",
            name="long-https-test",
            env={"VIRTUAL_HOST": f"https://{long_hostname}"},
            network_settings={"my-net": {"NetworkID": "my-net-id", "IPAddress": "10.0.0.12"}},
        )

        config_data = process_virtual_hosts(bt, {"my-net-id"})

        assert [host.hostname for host in config_data.host_list()] == [long_hostname]

    def test_http_virtual_host_allows_dns_valid_hostname_longer_than_64_chars(self):
        long_hostname = f"{'a' * 55}.example.com"
        assert len(long_hostname) > 64
        bt = BackendTarget(
            id="long-http-id",
            name="long-http-test",
            env={"VIRTUAL_HOST": long_hostname},
            network_settings={"my-net": {"NetworkID": "my-net-id", "IPAddress": "10.0.0.12"}},
        )

        config_data = process_virtual_hosts(bt, {"my-net-id"})

        hosts = list(config_data.host_list())
        assert len(hosts) == 1
        assert hosts[0].hostname == long_hostname

    def test_virtual_host_rejects_invalid_hostname(self):
        bt = BackendTarget(
            id="invalid-host-id",
            name="invalid-host-test",
            env={"VIRTUAL_HOST": "bad_host.example.com"},
            network_settings={"my-net": {"NetworkID": "my-net-id", "IPAddress": "10.0.0.12"}},
        )

        config_data = process_virtual_hosts(bt, {"my-net-id"})

        assert len(list(config_data.host_list())) == 0

    def test_https_virtual_host_allows_certificate_hostname_at_64_chars(self):
        hostname = f"{'a' * 52}.example.com"
        assert len(hostname) == 64
        bt = BackendTarget(
            id="max-https-id",
            name="max-https-test",
            env={"VIRTUAL_HOST": f"https://{hostname}"},
            network_settings={"my-net": {"NetworkID": "my-net-id", "IPAddress": "10.0.0.12"}},
        )

        config_data = process_virtual_hosts(bt, {"my-net-id"})

        hosts = list(config_data.host_list())
        assert len(hosts) == 1
        assert hosts[0].hostname == hostname

    def test_virtual_host_allows_wildcard_hostname(self):
        bt = BackendTarget(
            id="wildcard-host-id",
            name="wildcard-host-test",
            env={"VIRTUAL_HOST": "https://*.example.com"},
            network_settings={"my-net": {"NetworkID": "my-net-id", "IPAddress": "10.0.0.12"}},
        )

        config_data = process_virtual_hosts(bt, {"my-net-id"})

        hosts = list(config_data.host_list())
        assert len(hosts) == 1
        assert hosts[0].hostname == "*.example.com"

    def test_parse_host_entry_simple(self):
        h, loc, c, extras = _parse_host_entry("example.com")
        assert h.hostname == "example.com"
        assert loc == "/"
        assert c.scheme == "http"
        assert len(extras) == 0

    def test_parse_host_entry_with_port_and_path(self):
        h, loc, c, extras = _parse_host_entry("https://example.com:8443/foo -> http://backend:8080/bar")
        assert h.hostname == "example.com"
        assert h.port == 8443
        assert "https" in h.scheme
        assert loc == "/foo"
        assert c.scheme == "http"
        assert c.address == "backend"
        assert c.port == 8080
        assert c.path == "/bar"

    def test_parse_host_entry_with_extras(self):
        h, loc, c, extras = _parse_host_entry("example.com; client_max_body_size 100M; proxy_read_timeout 120")
        assert h.hostname == "example.com"
        assert ("client_max_body_size", "100M") in extras
        assert ("proxy_read_timeout", "120") in extras

    def test_parse_host_entry_with_equals_extra_syntax(self):
        h, loc, c, extras = _parse_host_entry("example.com; client_max_body_size=2g; proxy_read_timeout=120")
        assert h.hostname == "example.com"
        assert ("client_max_body_size", "2g") in extras
        assert ("proxy_read_timeout", "120") in extras

    def test_parse_host_entry_with_spaced_equals_extra_syntax(self):
        h, loc, c, extras = _parse_host_entry("example.com; client_max_body_size = 2g; proxy_read_timeout = 120")
        assert h.hostname == "example.com"
        assert ("client_max_body_size", "2g") in extras
        assert ("proxy_read_timeout", "120") in extras

    def test_parse_host_entry_preserves_equals_after_whitespace_splitter(self):
        h, loc, c, extras = _parse_host_entry("example.com; proxy_set_header Cookie=session=a=b")
        assert h.hostname == "example.com"
        assert ("proxy_set_header", "Cookie=session=a=b") in extras

    def test_parse_host_entry_keeps_repeated_directives(self):
        h, loc, c, extras = _parse_host_entry("example.com; allow 172.31.0.0/16; allow 10.0.0.0/8; deny all;")
        assert extras == [("allow", "172.31.0.0/16"), ("allow", "10.0.0.0/8"), ("deny", "all")]

    def test_remove_backend_cleans_only_its_injected_directives(self):
        known_networks = {"shared-net-id"}
        bad_backend = BackendTarget(
            id="bad-backend",
            name="bad-backend",
            env={"VIRTUAL_HOST": "dup.example.com; client_max_body_size=2g; proxy_read_timeout=10"},
            network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.11"}},
        )
        good_backend = BackendTarget(
            id="good-backend",
            name="good-backend",
            env={"VIRTUAL_HOST": "dup.example.com; client_max_body_size 5m; proxy_send_timeout 20"},
            network_settings={"shared": {"NetworkID": "shared-net-id", "IPAddress": "10.0.0.12"}},
        )

        aggregated = ProxyConfigData()
        for backend in (bad_backend, good_backend):
            config = process_virtual_hosts(backend, known_networks)
            for host in config.host_list():
                aggregated.add_host(host)

        host = aggregated.getHost("dup.example.com")
        assert host is not None
        injections_before = host.locations["/"].extras.get("injected", [])
        assert "client_max_body_size 2g" in injections_before
        assert "client_max_body_size 5m" not in injections_before

        removed, _ = aggregated.remove_backend("bad-backend")
        assert removed

        host_after = aggregated.getHost("dup.example.com")
        injections_after = host_after.locations["/"].extras.get("injected", [])
        assert "client_max_body_size 2g" not in injections_after
        assert "proxy_read_timeout 10" not in injections_after
        assert "client_max_body_size 5m" in injections_after
        assert "proxy_send_timeout 20" in injections_after
