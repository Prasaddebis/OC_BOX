from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from oci.exceptions import ServiceError

from scripts.provision_vm import ProvisionSettings
from scripts.provision_service import run_provisioning_service


class ProvisioningServiceTests(unittest.TestCase):
    def test_retries_capacity_until_provisioner_succeeds(self) -> None:
        settings = ProvisionSettings(
            compartment_id="ocid1.compartment.test",
            tenancy_id="ocid1.tenancy.test",
            region="ap-hyderabad-1",
            ssh_public_key="ssh-ed25519 test",
            max_attempts=3,
            retry_delay_seconds=60,
            fail_on_no_capacity=False,
        )
        compute = MagicMock()
        network = MagicMock()
        identity = MagicMock()
        sleep = MagicMock()
        provision = MagicMock(side_effect=[1, 0])

        with (
            patch("scripts.provision_service.build_oci_config", return_value={}),
            patch("scripts.provision_service.load_settings", return_value=settings),
            patch("scripts.provision_service.oci.core.ComputeClient", return_value=compute),
            patch("scripts.provision_service.oci.core.VirtualNetworkClient", return_value=network),
            patch("scripts.provision_service.oci.identity.IdentityClient", return_value=identity),
            patch("scripts.provision_service.provision", provision),
        ):
            run_provisioning_service(
                {"SERVICE_RETRY_DELAY_SECONDS": "120"},
                sleep_fn=sleep,
            )

        self.assertEqual(provision.call_count, 2)
        self.assertEqual(provision.call_args.args[0].max_attempts, 1)
        self.assertEqual(provision.call_args.args[0].retry_delay_seconds, 0)
        self.assertTrue(provision.call_args.args[0].fail_on_no_capacity)
        sleep.assert_called_once_with(120)

    def test_rejects_non_positive_retry_delay(self) -> None:
        with (
            patch("scripts.provision_service.build_oci_config", return_value={}),
            patch("scripts.provision_service.load_settings"),
        ):
            with self.assertRaisesRegex(ValueError, "at least 1"):
                run_provisioning_service({"SERVICE_RETRY_DELAY_SECONDS": "0"})

    def test_rate_limit_uses_longer_retry_delay(self) -> None:
        settings = ProvisionSettings(
            compartment_id="ocid1.compartment.test",
            tenancy_id="ocid1.tenancy.test",
            region="ap-hyderabad-1",
            ssh_public_key="ssh-ed25519 test",
        )
        rate_limit = ServiceError(
            status=429,
            code="TooManyRequests",
            headers={},
            message="Too many requests.",
        )
        sleep = MagicMock()

        with (
            patch("scripts.provision_service.build_oci_config", return_value={}),
            patch("scripts.provision_service.load_settings", return_value=settings),
            patch("scripts.provision_service.oci.core.ComputeClient"),
            patch("scripts.provision_service.oci.core.VirtualNetworkClient"),
            patch("scripts.provision_service.oci.identity.IdentityClient"),
            patch("scripts.provision_service.provision", side_effect=[rate_limit, 0]),
        ):
            run_provisioning_service(
                {"SERVICE_RETRY_DELAY_SECONDS": "120", "RATE_LIMIT_DELAY_SECONDS": "300"},
                sleep_fn=sleep,
            )

        sleep.assert_called_once_with(300)


if __name__ == "__main__":
    unittest.main()
