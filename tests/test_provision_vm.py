from __future__ import annotations

import base64
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from oci.exceptions import MaximumWaitTimeExceeded, ServiceError

from scripts.provision_vm import (
    ProvisionSettings,
    build_launch_details,
    build_oci_config,
    ensure_public_subnet,
    find_ubuntu_image,
    load_settings,
    normalize_private_key,
    provision,
)

SAMPLE_PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEowIBAAKCAQEAtestkeybodyline1\n"
    "MIIEowIBAAKCAQEAtestkeybodyline2\n"
    "-----END RSA PRIVATE KEY-----\n"
)

BASE_ENV = {
    "OCI_USER_OCID": "ocid1.user.oc1..aaaaaaaexampleuserocid1234567890",
    "OCI_TENANCY_OCID": "ocid1.tenancy.oc1..aaaaaaaexampletenancyocid12345",
    "OCI_FINGERPRINT": "aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99",
    "OCI_REGION": "us-ashburn-1",
    "OCI_PRIVATE_KEY": SAMPLE_PEM,
    "SSH_PUBLIC_KEY": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyForUnitTests user@host",
    # Existing A1 flow tests opt out; Micro has its own tests below.
    "TRY_MICRO": "false",
}


def _resp(data):
    return SimpleNamespace(data=data, has_next_page=False, next_page=None, headers={})


class OciTestCase(unittest.TestCase):
    def setUp(self) -> None:
        pagination = patch(
            "scripts.provision_vm.oci.pagination.list_call_get_all_results",
            side_effect=lambda list_func, *args, **kwargs: list_func(*args, **kwargs),
        )
        pagination.start()
        self.addCleanup(pagination.stop)


class ConfigAndSettingsTests(OciTestCase):
    def test_normalize_private_key_handles_pem_escaped_and_base64(self) -> None:
        self.assertEqual(normalize_private_key(SAMPLE_PEM), SAMPLE_PEM)

        escaped = SAMPLE_PEM.replace("\n", "\\n")
        self.assertEqual(normalize_private_key(escaped), SAMPLE_PEM)

        encoded = base64.b64encode(SAMPLE_PEM.encode("utf-8")).decode("ascii")
        self.assertEqual(normalize_private_key(encoded), SAMPLE_PEM)

    def test_normalize_private_key_rejects_invalid(self) -> None:
        with self.assertRaises(ValueError):
            normalize_private_key("not-a-valid-key!!!")

    def test_build_oci_config_validates_successfully(self) -> None:
        config = build_oci_config(BASE_ENV)
        self.assertEqual(config["region"], "us-ashburn-1")
        self.assertEqual(config["key_content"], SAMPLE_PEM)

    def test_build_oci_config_raises_on_missing_var(self) -> None:
        env = dict(BASE_ENV)
        del env["OCI_FINGERPRINT"]
        with self.assertRaises(ValueError):
            build_oci_config(env)

    def test_build_oci_config_reads_private_key_file(self) -> None:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False) as key_file:
            key_file.write(SAMPLE_PEM)
            key_path = key_file.name
        self.addCleanup(os.unlink, key_path)

        env = {key: value for key, value in BASE_ENV.items() if key != "OCI_PRIVATE_KEY"}
        env["OCI_PRIVATE_KEY_FILE"] = key_path
        config = build_oci_config(env)
        self.assertEqual(config["key_content"], SAMPLE_PEM)

    def test_load_settings_defaults_match_requested_free_tier_spec(self) -> None:
        env = {k: v for k, v in BASE_ENV.items() if k != "TRY_MICRO"}
        settings = load_settings(env)
        self.assertEqual(settings.shape, "VM.Standard.A1.Flex")
        self.assertEqual(settings.ocpus, 2.0)
        self.assertEqual(settings.memory_in_gbs, 12.0)
        self.assertEqual(settings.boot_volume_size_in_gbs, 100)
        self.assertTrue(settings.try_micro)
        self.assertEqual(settings.micro_shape, "VM.Standard.E2.1.Micro")
        self.assertEqual(settings.micro_boot_volume_size_in_gbs, 47)
        self.assertEqual(settings.micro_display_name, "oc-box-micro")
        self.assertEqual(settings.os_name, "Canonical Ubuntu")
        self.assertEqual(settings.os_version, "24.04")
        self.assertEqual(settings.compartment_id, BASE_ENV["OCI_TENANCY_OCID"])
        self.assertEqual(settings.open_tcp_ports, (22,))

    def test_load_settings_parses_extra_ports_and_validates_boot_volume(self) -> None:
        env = {**BASE_ENV, "OPEN_TCP_PORTS": "80, 443, 22"}
        settings = load_settings(env)
        self.assertEqual(settings.open_tcp_ports, (22, 80, 443))

        bad_env = {**BASE_ENV, "VM_BOOT_VOLUME_GB": "40"}
        with self.assertRaises(ValueError):
            load_settings(bad_env)


class ImageAndLaunchDetailsTests(OciTestCase):
    def test_find_ubuntu_image_prefers_standard_over_minimal(self) -> None:
        compute = MagicMock()
        minimal = SimpleNamespace(
            id="ocid1.image.minimal",
            display_name="Canonical-Ubuntu-24.04-Minimal-aarch64-2026.01.01-0",
        )
        standard = SimpleNamespace(
            id="ocid1.image.standard",
            display_name="Canonical-Ubuntu-24.04-aarch64-2026.01.01-0",
        )
        compute.list_images.return_value = _resp([minimal, standard])

        chosen = find_ubuntu_image(
            compute,
            compartment_id="ocid1.tenancy.oc1..test",
            shape="VM.Standard.A1.Flex",
            os_name="Canonical Ubuntu",
            os_version="24.04",
        )
        self.assertEqual(chosen.id, "ocid1.image.standard")

    def test_build_launch_details_uses_exact_ampere_shape_and_storage(self) -> None:
        settings = load_settings(BASE_ENV)
        details = build_launch_details(
            settings,
            availability_domain="Uocm:US-ASHBURN-AD-1",
            subnet_id="ocid1.subnet.oc1..test",
            image_id="ocid1.image.oc1..ubuntu2404",
        )
        self.assertEqual(details.shape, "VM.Standard.A1.Flex")
        self.assertEqual(details.shape_config.ocpus, 2.0)
        self.assertEqual(details.shape_config.memory_in_gbs, 12.0)
        self.assertEqual(details.source_details.boot_volume_size_in_gbs, 100)
        self.assertEqual(details.source_details.image_id, "ocid1.image.oc1..ubuntu2404")
        self.assertEqual(details.metadata["ssh_authorized_keys"], settings.ssh_public_key)
        self.assertIsNone(details.fault_domain)


class ProvisionFlowTests(OciTestCase):
    def _make_clients(self):
        compute = MagicMock()
        network = MagicMock()
        identity = MagicMock()
        return compute, network, identity

    def test_provision_skips_when_active_instance_already_exists(self) -> None:
        compute, network, identity = self._make_clients()
        compute.list_instances.return_value = _resp(
            [
                SimpleNamespace(
                    id="ocid1.instance.existing",
                    display_name="oc-box-ubuntu-2404",
                    lifecycle_state="RUNNING",
                    availability_domain="AD-1",
                    image_id="ocid1.image.1",
                )
            ]
        )
        compute.list_vnic_attachments.return_value = _resp(
            [SimpleNamespace(lifecycle_state="ATTACHED", vnic_id="ocid1.vnic.1")]
        )
        network.get_vnic.return_value = _resp(
            SimpleNamespace(public_ip="129.153.10.20", private_ip="10.0.0.5")
        )

        settings = load_settings(BASE_ENV)
        code = provision(settings, compute, network, identity)
        self.assertEqual(code, 0)
        compute.launch_instance.assert_not_called()

    def test_provision_retries_across_ads_on_capacity_error_and_succeeds(self) -> None:
        compute, network, identity = self._make_clients()
        compute.list_instances.return_value = _resp(
            [
                SimpleNamespace(
                    id="ocid1.instance.old",
                    display_name="oc-box-ubuntu-2404",
                    lifecycle_state="TERMINATED",
                )
            ]
        )
        compute.list_images.return_value = _resp(
            [
                SimpleNamespace(
                    id="ocid1.image.ubuntu2404",
                    display_name="Canonical-Ubuntu-24.04-aarch64-2026.01.01-0",
                )
            ]
        )
        identity.list_availability_domains.return_value = _resp(
            [SimpleNamespace(name="AD-1"), SimpleNamespace(name="AD-2")]
        )
        network.get_subnet.return_value = _resp(
            SimpleNamespace(id="ocid1.subnet.1", display_name="oc-box-subnet")
        )

        capacity_err = ServiceError(
            status=500,
            code="InternalError",
            headers={},
            message="Out of host capacity.",
        )
        launched = SimpleNamespace(id="ocid1.instance.new", lifecycle_state="PROVISIONING")
        running = SimpleNamespace(id="ocid1.instance.new", lifecycle_state="RUNNING")
        compute.launch_instance.side_effect = [capacity_err, _resp(launched)]
        compute.get_instance.return_value = _resp(running)
        compute.list_vnic_attachments.return_value = _resp(
            [SimpleNamespace(lifecycle_state="ATTACHED", vnic_id="ocid1.vnic.new")]
        )
        network.get_vnic.return_value = _resp(
            SimpleNamespace(public_ip="150.136.1.2", private_ip="10.0.0.10")
        )

        settings = load_settings({**BASE_ENV, "OCI_SUBNET_ID": "ocid1.subnet.1"})
        events = []
        with (
            patch("scripts.provision_vm.oci.wait_until", return_value=_resp(running)),
        ):
            code = provision(
                settings,
                compute,
                network,
                identity,
                sleep_fn=lambda _: None,
                progress_fn=lambda event, message, details: events.append(event),
            )

        self.assertEqual(code, 0)
        self.assertEqual(compute.launch_instance.call_count, 2)
        first_details = compute.launch_instance.call_args_list[0].args[0]
        second_details = compute.launch_instance.call_args_list[1].args[0]
        first_ad = first_details.availability_domain
        second_ad = second_details.availability_domain
        self.assertEqual((first_ad, second_ad), ("AD-1", "AD-2"))
        self.assertIsNone(first_details.fault_domain)
        self.assertIsNone(second_details.fault_domain)
        self.assertIn("attempt", events)
        self.assertIn("capacity", events)
        self.assertIn("complete", events)

    def test_post_launch_capacity_error_does_not_launch_duplicate_instance(self) -> None:
        compute, network, identity = self._make_clients()
        compute.list_instances.return_value = _resp([])
        compute.list_images.return_value = _resp(
            [
                SimpleNamespace(
                    id="ocid1.image.ubuntu2404",
                    display_name="Canonical-Ubuntu-24.04-aarch64-2026.01.01-0",
                )
            ]
        )
        identity.list_availability_domains.return_value = _resp(
            [SimpleNamespace(name="AD-1"), SimpleNamespace(name="AD-2")]
        )
        network.get_subnet.return_value = _resp(
            SimpleNamespace(id="ocid1.subnet.1", display_name="oc-box-subnet")
        )
        compute.launch_instance.return_value = _resp(
            SimpleNamespace(id="ocid1.instance.new")
        )
        capacity_err = ServiceError(
            status=500,
            code="InternalError",
            headers={},
            message="Out of host capacity.",
        )
        settings = load_settings(
            {
                **BASE_ENV,
                "OCI_SUBNET_ID": "ocid1.subnet.1",
                "MAX_ATTEMPTS": "3",
                "RETRY_DELAY_SECONDS": "0",
            }
        )

        with patch("scripts.provision_vm.oci.wait_until", side_effect=capacity_err):
            with self.assertRaises(ServiceError):
                provision(settings, compute, network, identity)

        compute.launch_instance.assert_called_once()

    def test_confirmed_terminated_false_start_retries_next_ad(self) -> None:
        compute, network, identity = self._make_clients()
        compute.list_instances.return_value = _resp([])
        compute.list_images.return_value = _resp(
            [
                SimpleNamespace(
                    id="ocid1.image.ubuntu2404",
                    display_name="Canonical-Ubuntu-24.04-aarch64-2026.01.01-0",
                )
            ]
        )
        identity.list_availability_domains.return_value = _resp(
            [SimpleNamespace(name="AD-1"), SimpleNamespace(name="AD-2")]
        )
        network.get_subnet.return_value = _resp(
            SimpleNamespace(id="ocid1.subnet.1", display_name="oc-box-subnet")
        )
        compute.launch_instance.side_effect = [
            _resp(SimpleNamespace(id="ocid1.instance.false-start")),
            _resp(SimpleNamespace(id="ocid1.instance.new")),
        ]
        compute.get_instance.side_effect = [
            _resp(SimpleNamespace(lifecycle_state="PROVISIONING")),
            _resp(SimpleNamespace(lifecycle_state="TERMINATED")),
            _resp(SimpleNamespace(lifecycle_state="PROVISIONING")),
        ]
        running = SimpleNamespace(id="ocid1.instance.new", lifecycle_state="RUNNING")
        compute.list_vnic_attachments.return_value = _resp(
            [SimpleNamespace(lifecycle_state="ATTACHED", vnic_id="ocid1.vnic.new")]
        )
        network.get_vnic.return_value = _resp(
            SimpleNamespace(public_ip="150.136.1.2", private_ip="10.0.0.10")
        )
        settings = load_settings({**BASE_ENV, "OCI_SUBNET_ID": "ocid1.subnet.1"})
        events = []
        sleeps = []

        with (
            patch(
                "scripts.provision_vm.oci.wait_until",
                side_effect=[MaximumWaitTimeExceeded(), _resp(running)],
            ),
        ):
            result = provision(
                settings,
                compute,
                network,
                identity,
                sleep_fn=sleeps.append,
                progress_fn=lambda event, message, details: events.append(event),
            )

        self.assertEqual(result, 0)
        self.assertEqual(compute.launch_instance.call_count, 2)
        self.assertEqual(sleeps, [300])
        self.assertIn("false_start", events)
        self.assertEqual(compute.launch_instance.call_args_list[1].args[0].availability_domain, "AD-2")

    def test_provision_respects_fail_on_no_capacity_flag(self) -> None:
        compute, network, identity = self._make_clients()
        compute.list_instances.return_value = _resp([])
        compute.list_images.return_value = _resp(
            [
                SimpleNamespace(
                    id="ocid1.image.ubuntu2404",
                    display_name="Canonical-Ubuntu-24.04-aarch64-2026.01.01-0",
                )
            ]
        )
        identity.list_availability_domains.return_value = _resp([SimpleNamespace(name="AD-1")])
        network.get_subnet.return_value = _resp(
            SimpleNamespace(id="ocid1.subnet.1", display_name="oc-box-subnet")
        )
        compute.launch_instance.side_effect = ServiceError(
            status=500,
            code="InternalError",
            headers={},
            message="Out of host capacity.",
        )

        sleeps: list[int] = []
        base_kwargs = dict(
            compartment_id=BASE_ENV["OCI_TENANCY_OCID"],
            tenancy_id=BASE_ENV["OCI_TENANCY_OCID"],
            region="us-ashburn-1",
            ssh_public_key=BASE_ENV["SSH_PUBLIC_KEY"],
            subnet_id="ocid1.subnet.1",
            try_micro=False,
            max_attempts=2,
            retry_delay_seconds=5,
        )

        code_soft = provision(
            ProvisionSettings(**base_kwargs, fail_on_no_capacity=False),
            compute,
            network,
            identity,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(code_soft, 0)
        self.assertEqual(sleeps, [5])

        code_hard = provision(
            ProvisionSettings(**base_kwargs, fail_on_no_capacity=True),
            compute,
            network,
            identity,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(code_hard, 1)

    def test_provision_raises_immediately_on_limit_exceeded(self) -> None:
        compute, network, identity = self._make_clients()
        compute.list_instances.return_value = _resp([])
        compute.list_images.return_value = _resp(
            [
                SimpleNamespace(
                    id="ocid1.image.ubuntu2404",
                    display_name="Canonical-Ubuntu-24.04-aarch64-2026.01.01-0",
                )
            ]
        )
        identity.list_availability_domains.return_value = _resp([SimpleNamespace(name="AD-1")])
        network.get_subnet.return_value = _resp(
            SimpleNamespace(id="ocid1.subnet.1", display_name="oc-box-subnet")
        )
        compute.launch_instance.side_effect = ServiceError(
            status=400,
            code="LimitExceeded",
            headers={},
            message="The following service limits were exceeded: standard-a1-core-count",
        )

        settings = load_settings(
            {**BASE_ENV, "OCI_SUBNET_ID": "ocid1.subnet.1", "MAX_ATTEMPTS": "3"}
        )
        with self.assertRaises(ServiceError):
            provision(settings, compute, network, identity, sleep_fn=lambda _: None)
        self.assertEqual(compute.launch_instance.call_count, 1)

    def test_dry_run_skips_network_and_launch(self) -> None:
        compute, network, identity = self._make_clients()
        compute.list_instances.return_value = _resp([])
        compute.list_images.return_value = _resp(
            [
                SimpleNamespace(
                    id="ocid1.image.ubuntu2404",
                    display_name="Canonical-Ubuntu-24.04-aarch64-2026.01.01-0",
                )
            ]
        )
        identity.list_availability_domains.return_value = _resp([SimpleNamespace(name="AD-1")])

        settings = load_settings({**BASE_ENV, "DRY_RUN": "true"})
        code = provision(settings, compute, network, identity)
        self.assertEqual(code, 0)
        network.create_vcn.assert_not_called()
        compute.launch_instance.assert_not_called()


class MicroProvisionTests(OciTestCase):
    def _clients(self, existing):
        compute, network, identity = MagicMock(), MagicMock(), MagicMock()
        compute.list_instances.return_value = _resp(existing)
        compute.list_images.return_value = _resp(
            [SimpleNamespace(id="ocid1.image.ubuntu2404",
                             display_name="Canonical-Ubuntu-24.04-2026.01.01-0")]
        )
        identity.list_availability_domains.return_value = _resp(
            [SimpleNamespace(name="AD-1")]
        )
        network.get_subnet.return_value = _resp(
            SimpleNamespace(id="ocid1.subnet.1", display_name="oc-box-subnet")
        )
        compute.list_vnic_attachments.return_value = _resp(
            [SimpleNamespace(lifecycle_state="ATTACHED", vnic_id="ocid1.vnic.1")]
        )
        network.get_vnic.return_value = _resp(
            SimpleNamespace(public_ip="129.153.10.20", private_ip="10.0.0.5")
        )
        return compute, network, identity

    def _settings(self):
        return load_settings(
            {**BASE_ENV, "TRY_MICRO": "true", "OCI_SUBNET_ID": "ocid1.subnet.1",
             "MAX_ATTEMPTS": "1", "RETRY_DELAY_SECONDS": "0"}
        )

    def test_micro_launched_first_then_a1_still_hunted(self) -> None:
        compute, network, identity = self._clients([])
        capacity_err = ServiceError(
            status=500, code="InternalError", headers={},
            message="Out of host capacity.",
        )
        compute.launch_instance.side_effect = [
            _resp(SimpleNamespace(id="ocid1.instance.micro")),
            capacity_err,
        ]
        compute.get_instance.return_value = _resp(
            SimpleNamespace(id="ocid1.instance.micro", lifecycle_state="PROVISIONING")
        )
        running_micro = SimpleNamespace(
            id="ocid1.instance.micro", display_name="oc-box-micro",
            lifecycle_state="RUNNING",
        )
        events = []
        with patch("scripts.provision_vm.oci.wait_until",
                   return_value=_resp(running_micro)):
            code = provision(
                self._settings(), compute, network, identity,
                sleep_fn=lambda _: None,
                progress_fn=lambda e, m, d: events.append(e),
            )
        # Micro obtained but A1 capacity failed: not complete, keep hunting.
        self.assertEqual(code, 1)
        self.assertIn("micro_complete", events)
        self.assertNotIn("complete", events)
        micro_details = compute.launch_instance.call_args_list[0].args[0]
        a1_details = compute.launch_instance.call_args_list[1].args[0]
        self.assertEqual(micro_details.shape, "VM.Standard.E2.1.Micro")
        self.assertEqual(micro_details.display_name, "oc-box-micro")
        self.assertEqual(micro_details.source_details.boot_volume_size_in_gbs, 47)
        self.assertIsNone(micro_details.shape_config)
        self.assertIsNone(micro_details.fault_domain)
        self.assertEqual(a1_details.shape, "VM.Standard.A1.Flex")
        self.assertEqual(a1_details.source_details.boot_volume_size_in_gbs, 100)

    def test_existing_micro_is_not_relaunched(self) -> None:
        existing = [SimpleNamespace(
            id="ocid1.instance.micro", display_name="oc-box-micro",
            lifecycle_state="RUNNING", availability_domain="AD-1",
        )]
        compute, network, identity = self._clients(existing)
        compute.launch_instance.side_effect = ServiceError(
            status=500, code="InternalError", headers={},
            message="Out of host capacity.",
        )
        events = []
        code = provision(
            self._settings(), compute, network, identity,
            sleep_fn=lambda _: None,
            progress_fn=lambda e, m, d: events.append(e),
        )
        self.assertEqual(code, 1)
        self.assertIn("micro_complete", events)
        # Only the A1 launch was attempted.
        self.assertEqual(compute.launch_instance.call_count, 1)
        self.assertEqual(
            compute.launch_instance.call_args_list[0].args[0].shape,
            "VM.Standard.A1.Flex",
        )

    def test_micro_nonretryable_error_does_not_stop_a1(self) -> None:
        compute, network, identity = self._clients([])
        limit_err = ServiceError(
            status=400, code="LimitExceeded", headers={},
            message="standard-e2-micro-core-count limit exceeded",
        )
        capacity_err = ServiceError(
            status=500, code="InternalError", headers={},
            message="Out of host capacity.",
        )
        compute.launch_instance.side_effect = [limit_err, capacity_err]
        events = []
        code = provision(
            self._settings(), compute, network, identity,
            sleep_fn=lambda _: None,
            progress_fn=lambda e, m, d: events.append(e),
        )
        self.assertEqual(code, 1)  # A1 capacity failure, service retries
        self.assertIn("micro_error", events)
        self.assertIn("micro_disabled", events)
        self.assertEqual(compute.launch_instance.call_count, 2)

    def test_rate_limit_raises_for_longer_backoff(self) -> None:
        compute, network, identity = self._clients([])
        compute.launch_instance.side_effect = ServiceError(
            status=429, code="TooManyRequests", headers={},
            message="Too many requests.",
        )
        with self.assertRaises(ServiceError):
            provision(self._settings(), compute, network, identity,
                      sleep_fn=lambda _: None)
        self.assertEqual(compute.launch_instance.call_count, 1)


class NetworkSetupTests(OciTestCase):
    def test_ensure_public_subnet_creates_vcn_igw_rules_and_subnet(self) -> None:
        network = MagicMock()
        vcn = SimpleNamespace(
            id="ocid1.vcn.1",
            display_name="oc-box-vcn",
            lifecycle_state="AVAILABLE",
            default_route_table_id="ocid1.rt.1",
            default_security_list_id="ocid1.sl.1",
        )
        igw = SimpleNamespace(
            id="ocid1.igw.1",
            display_name="oc-box-igw",
            lifecycle_state="AVAILABLE",
        )
        subnet = SimpleNamespace(
            id="ocid1.subnet.1",
            display_name="oc-box-subnet",
            lifecycle_state="AVAILABLE",
        )

        network.list_vcns.return_value = _resp([])
        network.create_vcn.return_value = _resp(vcn)
        network.get_vcn.return_value = _resp(vcn)

        network.list_internet_gateways.return_value = _resp([])
        network.create_internet_gateway.return_value = _resp(igw)
        network.get_internet_gateway.return_value = _resp(igw)

        network.get_route_table.return_value = _resp(SimpleNamespace(route_rules=[]))
        network.get_security_list.return_value = _resp(
            SimpleNamespace(ingress_security_rules=[], egress_security_rules=[])
        )

        network.list_subnets.return_value = _resp([])
        network.create_subnet.return_value = _resp(subnet)
        network.get_subnet.return_value = _resp(subnet)

        with patch(
            "scripts.provision_vm.oci.wait_until",
            side_effect=[_resp(vcn), _resp(igw), _resp(subnet)],
        ):
            subnet_id = ensure_public_subnet(
                network,
                compartment_id="ocid1.tenancy.oc1..test",
                explicit_subnet_id=None,
                open_tcp_ports=(22, 443),
            )

        self.assertEqual(subnet_id, "ocid1.subnet.1")
        network.create_vcn.assert_called_once()
        network.create_internet_gateway.assert_called_once()
        network.update_route_table.assert_called_once()
        network.update_security_list.assert_called_once()
        network.create_subnet.assert_called_once()


if __name__ == "__main__":
    unittest.main()
