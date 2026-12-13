from __future__ import annotations

import base64
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import oci
from oci.core.models import (
    CreateInternetGatewayDetails,
    CreateSubnetDetails,
    CreateVcnDetails,
    CreateVnicDetails,
    IngressSecurityRule,
    InstanceSourceViaImageDetails,
    LaunchInstanceDetails,
    LaunchInstanceShapeConfigDetails,
    PortRange,
    RouteRule,
    TcpOptions,
    UpdateRouteTableDetails,
    UpdateSecurityListDetails,
    EgressSecurityRule,
)
from oci.exceptions import MaximumWaitTimeExceeded, ServiceError

LOG = logging.getLogger("oc_box")

DEFAULT_VM_DISPLAY_NAME = "oc-box-ubuntu-2404"
DEFAULT_VM_SHAPE = "VM.Standard.A1.Flex"
DEFAULT_OCPUS = 2.0
DEFAULT_MEMORY_GB = 12.0
# 100 GB leaves room in the 200 GB Always Free storage pool for the
# Micro hunter's 47 GB boot volume (100 + 47 = 147 GB).
DEFAULT_BOOT_VOLUME_GB = 100
DEFAULT_MICRO_DISPLAY_NAME = "oc-box-micro"
DEFAULT_MICRO_SHAPE = "VM.Standard.E2.1.Micro"
DEFAULT_MICRO_BOOT_VOLUME_GB = 47
DEFAULT_OS_NAME = "Canonical Ubuntu"
DEFAULT_OS_VERSION = "24.04"
DEFAULT_VCN_NAME = "oc-box-vcn"
DEFAULT_VCN_CIDR = "10.0.0.0/16"
DEFAULT_VCN_DNS_LABEL = "ocboxvcn"
DEFAULT_IGW_NAME = "oc-box-igw"
DEFAULT_SUBNET_NAME = "oc-box-subnet"
DEFAULT_SUBNET_CIDR = "10.0.0.0/24"
DEFAULT_SUBNET_DNS_LABEL = "ocboxsubnet"

TERMINATED_STATES = {"TERMINATED", "TERMINATING"}


@dataclass(frozen=True)
class ProvisionSettings:
    compartment_id: str
    tenancy_id: str
    region: str
    ssh_public_key: str
    vm_display_name: str = DEFAULT_VM_DISPLAY_NAME
    shape: str = DEFAULT_VM_SHAPE
    ocpus: float = DEFAULT_OCPUS
    memory_in_gbs: float = DEFAULT_MEMORY_GB
    boot_volume_size_in_gbs: int = DEFAULT_BOOT_VOLUME_GB
    os_name: str = DEFAULT_OS_NAME
    os_version: str = DEFAULT_OS_VERSION
    image_id: str | None = None
    subnet_id: str | None = None
    availability_domain: str | None = None
    assign_public_ip: bool = True
    open_tcp_ports: tuple[int, ...] = (22,)
    max_attempts: int = 3
    retry_delay_seconds: int = 60
    dry_run: bool = False
    fail_on_no_capacity: bool = True
    # Also try to grab the free 1 GB Micro as an always-on hunter box.
    # The A1 remains the main prize; provisioning only completes on A1.
    try_micro: bool = True
    micro_display_name: str = DEFAULT_MICRO_DISPLAY_NAME
    micro_shape: str = DEFAULT_MICRO_SHAPE
    micro_boot_volume_size_in_gbs: int = DEFAULT_MICRO_BOOT_VOLUME_GB


@dataclass
class ProvisionContext:
    """Cache shared across service cycles to cut OCI API calls.

    Image, availability-domain and subnet lookups used to run every
    120-second cycle. They are now resolved once per process.
    """

    subnet_id: str | None = None
    availability_domains: list[str] | None = None
    images: dict[str, Any] = field(default_factory=dict)
    micro_reported: bool = False
    # Set when the Micro launch fails non-retryably (e.g. service limit):
    # stop trying the Micro in this process, keep hunting the A1.
    micro_disabled: bool = False


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    raise ValueError(f"Invalid boolean value: {value!r}")


def _parse_ports(raw_ports: str | None) -> tuple[int, ...]:
    ports: list[int] = [22]
    if raw_ports:
        for item in raw_ports.split(","):
            token = item.strip()
            if not token:
                continue
            port = int(token)
            if not 1 <= port <= 65535:
                raise ValueError(f"TCP port out of range (1-65535): {port}")
            if port not in ports:
                ports.append(port)
    return tuple(ports)


def normalize_private_key(raw_key: str) -> str:
    key = raw_key.strip()
    if not key:
        raise ValueError("OCI_PRIVATE_KEY is empty.")

    if "\\n" in key and "\n" not in key:
        key = key.replace("\\n", "\n")

    if "BEGIN " not in key:
        try:
            decoded = base64.b64decode(key, validate=True).decode("utf-8")
            key = decoded.strip()
        except Exception as exc:
            raise ValueError(
                "OCI_PRIVATE_KEY does not look like a PEM private key or valid base64-encoded PEM."
            ) from exc

    key = key.replace("\r\n", "\n").strip() + "\n"
    if "BEGIN " not in key or "PRIVATE KEY" not in key:
        raise ValueError("OCI_PRIVATE_KEY is missing PEM PRIVATE KEY headers.")
    return key


def validate_ssh_public_key(raw_key: str) -> str:
    key = raw_key.strip()
    if not key:
        raise ValueError("SSH_PUBLIC_KEY is empty.")
    valid_prefixes = ("ssh-rsa ", "ssh-ed25519 ", "ecdsa-sha2-", "sk-ssh-", "sk-ecdsa-")
    if not key.startswith(valid_prefixes):
        raise ValueError(
            "SSH_PUBLIC_KEY must be an OpenSSH public key (e.g. starting with 'ssh-ed25519 ' or 'ssh-rsa ')."
        )
    return key


def build_oci_config(env: Mapping[str, str]) -> dict[str, Any]:
    private_key = env.get("OCI_PRIVATE_KEY", "").strip()
    private_key_file = env.get("OCI_PRIVATE_KEY_FILE", "").strip()
    if private_key and private_key_file:
        raise ValueError("Set only one of OCI_PRIVATE_KEY or OCI_PRIVATE_KEY_FILE.")
    if private_key_file:
        try:
            private_key = Path(private_key_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"Unable to read OCI_PRIVATE_KEY_FILE: {exc}") from exc

    required_vars = (
        "OCI_USER_OCID",
        "OCI_TENANCY_OCID",
        "OCI_FINGERPRINT",
        "OCI_REGION",
    )
    missing = [name for name in required_vars if not env.get(name, "").strip()]
    if not private_key:
        missing.append("OCI_PRIVATE_KEY or OCI_PRIVATE_KEY_FILE")
    if missing:
        raise ValueError(f"Missing required environment variables: {', '.join(missing)}")

    config: dict[str, Any] = {
        "user": env["OCI_USER_OCID"].strip(),
        "tenancy": env["OCI_TENANCY_OCID"].strip(),
        "fingerprint": env["OCI_FINGERPRINT"].strip(),
        "region": env["OCI_REGION"].strip(),
        "key_content": normalize_private_key(private_key),
    }
    passphrase = env.get("OCI_KEY_PASSPHRASE", "").strip()
    if passphrase:
        config["pass_phrase"] = passphrase

    oci.config.validate_config(config)
    return config


def load_settings(env: Mapping[str, str]) -> ProvisionSettings:
    tenancy_id = env.get("OCI_TENANCY_OCID", "").strip()
    if not tenancy_id:
        raise ValueError("OCI_TENANCY_OCID is required.")
    region = env.get("OCI_REGION", "").strip()
    if not region:
        raise ValueError("OCI_REGION is required.")

    ssh_public_key = validate_ssh_public_key(env.get("SSH_PUBLIC_KEY", ""))
    compartment_id = env.get("OCI_COMPARTMENT_ID", "").strip() or tenancy_id
    vm_display_name = env.get("VM_DISPLAY_NAME", "").strip() or DEFAULT_VM_DISPLAY_NAME
    shape = env.get("VM_SHAPE", "").strip() or DEFAULT_VM_SHAPE

    ocpus = float(env.get("VM_OCPUS", "").strip() or DEFAULT_OCPUS)
    memory_in_gbs = float(env.get("VM_MEMORY_GB", "").strip() or DEFAULT_MEMORY_GB)
    boot_volume_size_in_gbs = int(env.get("VM_BOOT_VOLUME_GB", "").strip() or DEFAULT_BOOT_VOLUME_GB)
    micro_boot_volume_size_in_gbs = int(
        env.get("MICRO_BOOT_VOLUME_GB", "").strip() or DEFAULT_MICRO_BOOT_VOLUME_GB
    )
    if ocpus <= 0 or memory_in_gbs <= 0:
        raise ValueError("VM_OCPUS and VM_MEMORY_GB must be positive numbers.")
    if boot_volume_size_in_gbs < 47:
        raise ValueError("VM_BOOT_VOLUME_GB must be at least 47 GB (OCI minimum).")
    if micro_boot_volume_size_in_gbs < 47:
        raise ValueError("MICRO_BOOT_VOLUME_GB must be at least 47 GB (OCI minimum).")

    max_attempts = int(env.get("MAX_ATTEMPTS", "").strip() or 3)
    retry_delay_seconds = int(env.get("RETRY_DELAY_SECONDS", "").strip() or 60)
    if max_attempts < 1:
        raise ValueError("MAX_ATTEMPTS must be >= 1.")
    if retry_delay_seconds < 0:
        raise ValueError("RETRY_DELAY_SECONDS must be >= 0.")

    return ProvisionSettings(
        compartment_id=compartment_id,
        tenancy_id=tenancy_id,
        region=region,
        ssh_public_key=ssh_public_key,
        vm_display_name=vm_display_name,
        shape=shape,
        ocpus=ocpus,
        memory_in_gbs=memory_in_gbs,
        boot_volume_size_in_gbs=boot_volume_size_in_gbs,
        os_name=env.get("VM_OS", "").strip() or DEFAULT_OS_NAME,
        os_version=env.get("VM_OS_VERSION", "").strip() or DEFAULT_OS_VERSION,
        image_id=env.get("OCI_IMAGE_ID", "").strip() or None,
        subnet_id=env.get("OCI_SUBNET_ID", "").strip() or None,
        availability_domain=env.get("OCI_AVAILABILITY_DOMAIN", "").strip() or None,
        assign_public_ip=_parse_bool(env.get("ASSIGN_PUBLIC_IP"), True),
        open_tcp_ports=_parse_ports(env.get("OPEN_TCP_PORTS")),
        max_attempts=max_attempts,
        retry_delay_seconds=retry_delay_seconds,
        dry_run=_parse_bool(env.get("DRY_RUN"), False),
        fail_on_no_capacity=_parse_bool(env.get("FAIL_ON_NO_CAPACITY"), True),
        try_micro=_parse_bool(env.get("TRY_MICRO"), True),
        micro_display_name=(
            env.get("MICRO_DISPLAY_NAME", "").strip() or DEFAULT_MICRO_DISPLAY_NAME
        ),
        micro_boot_volume_size_in_gbs=micro_boot_volume_size_in_gbs,
    )


def write_step_summary(markdown: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    try:
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write(markdown.rstrip() + "\n")
    except OSError as exc:
        LOG.warning("Failed to write GITHUB_STEP_SUMMARY: %s", exc)


def find_existing_instance(
    compute_client: oci.core.ComputeClient,
    compartment_id: str,
    display_name: str,
) -> Any | None:
    instances = oci.pagination.list_call_get_all_results(
        compute_client.list_instances,
        compartment_id=compartment_id,
        display_name=display_name,
    ).data
    for instance in instances:
        if getattr(instance, "lifecycle_state", None) not in TERMINATED_STATES:
            return instance
    return None


def find_existing_instances(
    compute_client: oci.core.ComputeClient,
    compartment_id: str,
    display_names: Sequence[str],
) -> dict[str, Any]:
    """One list call for every target VM name (A1 + Micro)."""
    wanted = set(display_names)
    found: dict[str, Any] = {}
    instances = oci.pagination.list_call_get_all_results(
        compute_client.list_instances,
        compartment_id=compartment_id,
    ).data
    for instance in instances:
        name = getattr(instance, "display_name", None)
        if name in wanted and name not in found:
            if getattr(instance, "lifecycle_state", None) not in TERMINATED_STATES:
                found[name] = instance
    return found


def get_instance_ips(
    compute_client: oci.core.ComputeClient,
    network_client: oci.core.VirtualNetworkClient,
    compartment_id: str,
    instance_id: str,
) -> tuple[str | None, str | None]:
    attachments = oci.pagination.list_call_get_all_results(
        compute_client.list_vnic_attachments,
        compartment_id=compartment_id,
        instance_id=instance_id,
    ).data
    for attachment in attachments:
        if getattr(attachment, "lifecycle_state", None) == "ATTACHED" and attachment.vnic_id:
            vnic = network_client.get_vnic(attachment.vnic_id).data
            return getattr(vnic, "public_ip", None), getattr(vnic, "private_ip", None)
    return None, None


def find_ubuntu_image(
    compute_client: oci.core.ComputeClient,
    compartment_id: str,
    shape: str,
    os_name: str,
    os_version: str,
) -> Any:
    images = oci.pagination.list_call_get_all_results(
        compute_client.list_images,
        compartment_id=compartment_id,
        operating_system=os_name,
        operating_system_version=os_version,
        shape=shape,
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data
    if not images:
        raise RuntimeError(
            f"No OCI images found for OS={os_name!r}, version={os_version!r}, shape={shape!r}."
        )
    # Prefer standard Canonical Ubuntu LTS image over Minimal unless only Minimal is available.
    for image in images:
        if "minimal" not in (image.display_name or "").lower():
            return image
    return images[0]


def get_availability_domains(
    identity_client: oci.identity.IdentityClient,
    tenancy_id: str,
    preferred_ad: str | None,
) -> list[str]:
    if preferred_ad:
        return [preferred_ad]
    ads = oci.pagination.list_call_get_all_results(
        identity_client.list_availability_domains,
        compartment_id=tenancy_id,
    ).data
    if not ads:
        raise RuntimeError("No Availability Domains found for tenancy.")
    return [ad.name for ad in ads]


def _ensure_route_table_has_igw(
    network_client: oci.core.VirtualNetworkClient,
    route_table_id: str,
    igw_id: str,
) -> None:
    rt = network_client.get_route_table(route_table_id).data
    rules = list(rt.route_rules or [])
    has_default_route = any(
        rule.network_entity_id == igw_id
        and (rule.destination == "0.0.0.0/0" or rule.cidr_block == "0.0.0.0/0")
        for rule in rules
    )
    if has_default_route:
        return

    rules.append(
        RouteRule(
            destination="0.0.0.0/0",
            destination_type="CIDR_BLOCK",
            network_entity_id=igw_id,
            description="Default route to Internet Gateway",
        )
    )
    network_client.update_route_table(
        route_table_id,
        UpdateRouteTableDetails(route_rules=rules),
    )
    LOG.info("Updated route table %s with 0.0.0.0/0 -> %s", route_table_id, igw_id)


def _has_tcp_ingress_port(rules: Sequence[IngressSecurityRule], port: int) -> bool:
    for rule in rules:
        if rule.protocol == "6" and rule.source == "0.0.0.0/0" and rule.tcp_options:
            port_range = rule.tcp_options.destination_port_range
            if port_range and port_range.min <= port <= port_range.max:
                return True
    return False


def _ensure_security_list_rules(
    network_client: oci.core.VirtualNetworkClient,
    security_list_id: str,
    open_tcp_ports: Sequence[int],
) -> None:
    sec_list = network_client.get_security_list(security_list_id).data
    ingress_rules = list(sec_list.ingress_security_rules or [])
    egress_rules = list(sec_list.egress_security_rules or [])
    changed = False

    for port in open_tcp_ports:
        if not _has_tcp_ingress_port(ingress_rules, port):
            ingress_rules.append(
                IngressSecurityRule(
                    protocol="6",
                    source="0.0.0.0/0",
                    source_type="CIDR_BLOCK",
                    is_stateless=False,
                    tcp_options=TcpOptions(
                        destination_port_range=PortRange(min=port, max=port)
                    ),
                    description=f"Allow inbound TCP port {port}",
                )
            )
            changed = True

    has_egress_all = any(
        rule.protocol == "all" and rule.destination == "0.0.0.0/0"
        for rule in egress_rules
    )
    if not has_egress_all:
        egress_rules.append(
            EgressSecurityRule(
                protocol="all",
                destination="0.0.0.0/0",
                destination_type="CIDR_BLOCK",
                is_stateless=False,
                description="Allow all outbound traffic",
            )
        )
        changed = True

    if changed:
        network_client.update_security_list(
            security_list_id,
            UpdateSecurityListDetails(
                ingress_security_rules=ingress_rules,
                egress_security_rules=egress_rules,
            ),
        )
        LOG.info("Updated security list %s with TCP ports %s", security_list_id, list(open_tcp_ports))


def ensure_public_subnet(
    network_client: oci.core.VirtualNetworkClient,
    compartment_id: str,
    explicit_subnet_id: str | None,
    open_tcp_ports: Sequence[int],
) -> str:
    if explicit_subnet_id:
        subnet = network_client.get_subnet(explicit_subnet_id).data
        LOG.info("Using existing subnet %s (%s)", subnet.display_name, subnet.id)
        return subnet.id

    vcns = oci.pagination.list_call_get_all_results(
        network_client.list_vcns,
        compartment_id=compartment_id,
        display_name=DEFAULT_VCN_NAME,
    ).data
    if vcns:
        vcn = vcns[0]
        LOG.info("Reusing VCN %s (%s)", vcn.display_name, vcn.id)
    else:
        created_vcn = network_client.create_vcn(
            CreateVcnDetails(
                cidr_blocks=[DEFAULT_VCN_CIDR],
                compartment_id=compartment_id,
                display_name=DEFAULT_VCN_NAME,
                dns_label=DEFAULT_VCN_DNS_LABEL,
            )
        ).data
        vcn = oci.wait_until(
            network_client,
            network_client.get_vcn(created_vcn.id),
            "lifecycle_state",
            "AVAILABLE",
            max_wait_seconds=120,
        ).data
        LOG.info("Created VCN %s (%s)", vcn.display_name, vcn.id)

    igws = oci.pagination.list_call_get_all_results(
        network_client.list_internet_gateways,
        compartment_id=compartment_id,
        vcn_id=vcn.id,
        display_name=DEFAULT_IGW_NAME,
    ).data
    if igws:
        igw = igws[0]
        LOG.info("Reusing Internet Gateway %s (%s)", igw.display_name, igw.id)
    else:
        created_igw = network_client.create_internet_gateway(
            CreateInternetGatewayDetails(
                compartment_id=compartment_id,
                vcn_id=vcn.id,
                display_name=DEFAULT_IGW_NAME,
                is_enabled=True,
            )
        ).data
        igw = oci.wait_until(
            network_client,
            network_client.get_internet_gateway(created_igw.id),
            "lifecycle_state",
            "AVAILABLE",
            max_wait_seconds=120,
        ).data
        LOG.info("Created Internet Gateway %s (%s)", igw.display_name, igw.id)

    _ensure_route_table_has_igw(network_client, vcn.default_route_table_id, igw.id)
    _ensure_security_list_rules(network_client, vcn.default_security_list_id, open_tcp_ports)

    subnets = oci.pagination.list_call_get_all_results(
        network_client.list_subnets,
        compartment_id=compartment_id,
        vcn_id=vcn.id,
        display_name=DEFAULT_SUBNET_NAME,
    ).data
    if subnets:
        subnet = subnets[0]
        LOG.info("Reusing regional subnet %s (%s)", subnet.display_name, subnet.id)
        return subnet.id

    created_subnet = network_client.create_subnet(
        CreateSubnetDetails(
            cidr_block=DEFAULT_SUBNET_CIDR,
            compartment_id=compartment_id,
            vcn_id=vcn.id,
            display_name=DEFAULT_SUBNET_NAME,
            dns_label=DEFAULT_SUBNET_DNS_LABEL,
            prohibit_public_ip_on_vnic=False,
        )
    ).data
    subnet = oci.wait_until(
        network_client,
        network_client.get_subnet(created_subnet.id),
        "lifecycle_state",
        "AVAILABLE",
        max_wait_seconds=120,
    ).data
    LOG.info("Created regional public subnet %s (%s)", subnet.display_name, subnet.id)
    return subnet.id


def is_rate_limit_error(exc: ServiceError) -> bool:
    return exc.status == 429 or (exc.code or "").lower() == "toomanyrequests"


def is_retryable_capacity_error(exc: ServiceError) -> bool:
    message = (exc.message or "").lower()
    code = (exc.code or "").lower()
    if "out of host capacity" in message or "out of capacity" in message:
        return True
    if exc.status in (429, 502, 503) or code in {"toomanyrequests", "serviceunavailable"}:
        return True
    if exc.status == 500 and code == "internalerror":
        return True
    return False


def build_launch_details(
    settings: ProvisionSettings,
    availability_domain: str,
    subnet_id: str,
    image_id: str,
    fault_domain: str | None = None,
    display_name: str | None = None,
    shape: str | None = None,
    boot_volume_size_in_gbs: int | None = None,
) -> LaunchInstanceDetails:
    shape = shape or settings.shape
    # The Micro is a fixed shape: sending a shape_config can be rejected,
    # so only flexible shapes (A1) get one. No fault domain is set by
    # default, letting Oracle place the VM anywhere in the AD.
    shape_config = None
    if shape == settings.shape:
        shape_config = LaunchInstanceShapeConfigDetails(
            ocpus=settings.ocpus,
            memory_in_gbs=settings.memory_in_gbs,
        )
    return LaunchInstanceDetails(
        availability_domain=availability_domain,
        fault_domain=fault_domain,
        compartment_id=settings.compartment_id,
        display_name=display_name or settings.vm_display_name,
        shape=shape,
        shape_config=shape_config,
        source_details=InstanceSourceViaImageDetails(
            image_id=image_id,
            boot_volume_size_in_gbs=(
                boot_volume_size_in_gbs or settings.boot_volume_size_in_gbs
            ),
        ),
        create_vnic_details=CreateVnicDetails(
            subnet_id=subnet_id,
            assign_public_ip=settings.assign_public_ip,
        ),
        metadata={"ssh_authorized_keys": settings.ssh_public_key},
    )


def _format_summary(
    status_title: str,
    settings: ProvisionSettings,
    image_name: str | None = None,
    image_id: str | None = None,
    instance_id: str | None = None,
    availability_domain: str | None = None,
    lifecycle_state: str | None = None,
    public_ip: str | None = None,
    private_ip: str | None = None,
    notes: str | None = None,
) -> str:
    lines = [
        f"## {status_title}",
        "",
        f"- **VM Name**: `{settings.vm_display_name}`",
        f"- **Region**: `{settings.region}`",
        f"- **Shape**: `{settings.shape}` ({settings.ocpus:g} OCPU, {settings.memory_in_gbs:g} GB RAM, {settings.boot_volume_size_in_gbs} GB Boot Volume)",
    ]
    if image_name or image_id:
        lines.append(f"- **Image**: `{image_name or 'custom'}` (`{image_id}`)")
    if availability_domain:
        lines.append(f"- **Availability Domain**: `{availability_domain}`")
    if instance_id:
        lines.append(f"- **Instance OCID**: `{instance_id}`")
    if lifecycle_state:
        lines.append(f"- **Lifecycle State**: `{lifecycle_state}`")
    if private_ip:
        lines.append(f"- **Private IP**: `{private_ip}`")
    if public_ip:
        lines.append(f"- **Public IP**: `{public_ip}`")
        lines.append(f"- **SSH**: `ssh ubuntu@{public_ip}`")
    if notes:
        lines.extend(["", notes])
    return "\n".join(lines)


def _try_launch(
    settings: ProvisionSettings,
    compute_client: oci.core.ComputeClient,
    *,
    label: str,
    event_prefix: str,
    display_name: str,
    shape: str,
    boot_volume_size_in_gbs: int,
    image_id: str,
    availability_domains: Sequence[str],
    subnet_id: str,
    report: Callable[[str, str, Mapping[str, str] | None], None],
    sleep_fn: Any,
    false_start_delay_seconds: int = 0,
) -> tuple[Any | None, str | None, ServiceError | None]:
    """Try each AD once. Returns (instance, ad, last_capacity_error).

    Rate-limit errors are raised so the service loop can back off for
    the longer rate-limit delay instead of the normal retry delay.
    No fault domain is specified: Oracle may place the VM anywhere
    in the availability domain, which is the widest capacity pool.
    """
    last_capacity_error: ServiceError | None = None
    for ad in availability_domains:
        LOG.info("Trying %s launch_instance in AD %s...", label, ad)
        report(
            f"{event_prefix}attempt",
            f"Attempting {label} launch in {ad}.",
            {"availability_domain": ad},
        )
        details = build_launch_details(
            settings,
            ad,
            subnet_id,
            image_id,
            display_name=display_name,
            shape=shape,
            boot_volume_size_in_gbs=boot_volume_size_in_gbs,
        )
        try:
            launched = compute_client.launch_instance(details).data
        except ServiceError as exc:
            if is_rate_limit_error(exc):
                LOG.warning(
                    "Rate limited launching %s in %s (status=%s, code=%s): %s",
                    label, ad, exc.status, exc.code, exc.message,
                )
                report(
                    f"{event_prefix}capacity",
                    f"Rate limited launching {label} in {ad}: {exc.message}",
                    {"availability_domain": ad, "status": str(exc.status),
                     "code": exc.code or ""},
                )
                raise
            if is_retryable_capacity_error(exc):
                last_capacity_error = exc
                LOG.warning(
                    "Capacity/transient error launching %s in %s "
                    "(status=%s, code=%s): %s",
                    label, ad, exc.status, exc.code, exc.message,
                )
                report(
                    f"{event_prefix}capacity",
                    f"Capacity/transient error launching {label} in {ad}: "
                    f"{exc.message}",
                    {"availability_domain": ad, "status": str(exc.status),
                     "code": exc.code or ""},
                )
                continue
            LOG.error(
                "Non-retryable OCI error launching %s in %s "
                "(status=%s, code=%s): %s",
                label, ad, exc.status, exc.code, exc.message,
            )
            report(
                f"{event_prefix}error",
                f"Non-retryable error launching {label} in {ad} "
                f"({exc.status}/{exc.code}): {exc.message}",
                {"availability_domain": ad, "status": str(exc.status),
                 "code": exc.code or ""},
            )
            raise
        LOG.info(
            "%s launch accepted! OCID=%s, AD=%s, waiting for RUNNING...",
            label, launched.id, ad,
        )
        report(
            f"{event_prefix}launch_accepted",
            f"OCI accepted the {label} launch request in {ad}; "
            "waiting for the VM to become RUNNING.",
            {"instance_id": launched.id, "availability_domain": ad},
        )
        try:
            instance = oci.wait_until(
                compute_client,
                compute_client.get_instance(launched.id),
                "lifecycle_state",
                "RUNNING",
                max_wait_seconds=300,
            ).data
        except MaximumWaitTimeExceeded:
            latest = compute_client.get_instance(launched.id).data
            if latest.lifecycle_state not in TERMINATED_STATES:
                raise
            LOG.warning(
                "OCI terminated the accepted %s launch %s before RUNNING.",
                label, launched.id,
            )
            report(
                f"{event_prefix}false_start",
                f"OCI terminated the {label} launch in {ad} "
                "before it became RUNNING.",
                {"instance_id": launched.id, "availability_domain": ad},
            )
            if false_start_delay_seconds > 0:
                sleep_fn(false_start_delay_seconds)
            continue
        return instance, ad, last_capacity_error
    return None, None, last_capacity_error


def provision(
    settings: ProvisionSettings,
    compute_client: oci.core.ComputeClient,
    network_client: oci.core.VirtualNetworkClient,
    identity_client: oci.identity.IdentityClient,
    sleep_fn: Any = time.sleep,
    progress_fn: Callable[[str, str, Mapping[str, str] | None], None] | None = None,
    context: ProvisionContext | None = None,
) -> int:
    """One provisioning cycle.

    Order: existing A1 wins (complete). Otherwise try the free Micro
    hunter first (if enabled and not already present), then the A1.
    Getting the Micro does NOT complete provisioning: the A1 is the
    main prize, and the service keeps hunting it until Sai migrates
    the hunter onto the Micro and stops this service himself.
    """
    context = context or ProvisionContext()

    def report(event: str, message: str, details: Mapping[str, str] | None = None) -> None:
        if progress_fn is not None:
            progress_fn(event, message, details)

    names = [settings.vm_display_name]
    if settings.try_micro:
        names.append(settings.micro_display_name)
    existing = find_existing_instances(
        compute_client, settings.compartment_id, names
    )
    micro_existing = existing.get(settings.micro_display_name)

    def report_micro(instance: Any, ad: str | None) -> None:
        if context.micro_reported:
            return
        context.micro_reported = True
        pub_ip, priv_ip = get_instance_ips(
            compute_client, network_client,
            settings.compartment_id, instance.id,
        )
        LOG.info(
            "Micro hunter VM ready: %s (OCID=%s, state=%s, public_ip=%s).",
            instance.display_name, instance.id,
            instance.lifecycle_state, pub_ip,
        )
        report(
            "micro_complete",
            f"Micro hunter VM is ready: {instance.display_name} "
            f"({instance.lifecycle_state}). Migrate the hunter onto it, "
            "then stop the Render service. A1 hunting continues until then.",
            {
                "instance_id": instance.id,
                "availability_domain": ad or getattr(
                    instance, "availability_domain", "") or "",
                "public_ip": pub_ip or "",
                "private_ip": priv_ip or "",
                "lifecycle_state": instance.lifecycle_state,
            },
        )

    if micro_existing is not None:
        report_micro(micro_existing, None)

    a1_existing = existing.get(settings.vm_display_name)
    if a1_existing is not None:
        pub_ip, priv_ip = get_instance_ips(
            compute_client, network_client,
            settings.compartment_id, a1_existing.id,
        )
        LOG.info(
            "Instance %s already exists (OCID=%s, state=%s, public_ip=%s). "
            "Skipping creation.",
            a1_existing.display_name, a1_existing.id,
            a1_existing.lifecycle_state, pub_ip,
        )
        report(
            "complete",
            f"Existing VM found: {a1_existing.display_name} "
            f"({a1_existing.lifecycle_state}).",
            {
                "instance_id": a1_existing.id,
                "public_ip": pub_ip or "",
                "private_ip": priv_ip or "",
                "lifecycle_state": a1_existing.lifecycle_state,
            },
        )
        write_step_summary(
            _format_summary(
                "OCI VM Already Exists (No Action Needed)",
                settings,
                image_id=getattr(a1_existing, "image_id", None),
                instance_id=a1_existing.id,
                availability_domain=getattr(
                    a1_existing, "availability_domain", None),
                lifecycle_state=a1_existing.lifecycle_state,
                public_ip=pub_ip,
                private_ip=priv_ip,
                notes="Provisioning is complete. You can stop the Render "
                      "service if you no longer need it.",
            )
        )
        return 0

    def resolve_image(shape: str) -> Any:
        if shape not in context.images:
            if settings.image_id and shape == settings.shape:
                context.images[shape] = compute_client.get_image(
                    settings.image_id).data
            else:
                context.images[shape] = find_ubuntu_image(
                    compute_client, settings.compartment_id, shape,
                    settings.os_name, settings.os_version,
                )
            LOG.info("Selected %s image: %s (%s)", shape,
                     context.images[shape].display_name,
                     context.images[shape].id)
        return context.images[shape]

    if context.availability_domains is None:
        context.availability_domains = get_availability_domains(
            identity_client, settings.tenancy_id,
            settings.availability_domain,
        )
        LOG.info("Target Availability Domains: %s",
                 context.availability_domains)
    ads = context.availability_domains
    a1_image = resolve_image(settings.shape)
    micro_image = resolve_image(settings.micro_shape) if settings.try_micro else None

    if settings.dry_run:
        LOG.info("DRY_RUN=true: skipping network creation and instance launch.")
        report("complete", "Dry run completed; no OCI resources were created.")
        write_step_summary(
            _format_summary(
                "OCI Dry Run Succeeded",
                settings,
                image_name=a1_image.display_name,
                image_id=a1_image.id,
                availability_domain=", ".join(ads),
                notes="Credentials, image lookup, and availability domain "
                      "discovery succeeded. No resources were created.",
            )
        )
        return 0

    if context.subnet_id is None:
        context.subnet_id = ensure_public_subnet(
            network_client, settings.compartment_id,
            settings.subnet_id, settings.open_tcp_ports,
        )
    subnet_id = context.subnet_id

    # 1) Free Micro hunter first (once it exists, this is skipped).
    # A Micro failure must never kill A1 hunting: on a non-retryable
    # Micro error, disable Micro tries for this process and continue.
    if (
        settings.try_micro
        and not context.micro_disabled
        and micro_existing is None
        and micro_image is not None
    ):
        try:
            micro, micro_ad, _ = _try_launch(
                settings, compute_client,
                label="Micro", event_prefix="micro_",
                display_name=settings.micro_display_name,
                shape=settings.micro_shape,
                boot_volume_size_in_gbs=settings.micro_boot_volume_size_in_gbs,
                image_id=micro_image.id,
                availability_domains=ads, subnet_id=subnet_id,
                report=report, sleep_fn=sleep_fn,
            )
        except ServiceError as exc:
            if is_rate_limit_error(exc):
                raise
            context.micro_disabled = True
            LOG.error(
                "Micro hunting disabled for this process after "
                "non-retryable error; A1 hunting continues."
            )
            report(
                "micro_disabled",
                "Micro hunting disabled after a non-retryable error; "
                "A1 hunting continues. Check the Micro error above.",
                {"status": str(exc.status), "code": exc.code or ""},
            )
        else:
            if micro is not None:
                report_micro(micro, micro_ad)

    # 2) The main prize: Ampere A1 2 OCPU / 12 GB.
    last_capacity_error: ServiceError | None = None
    for attempt in range(1, settings.max_attempts + 1):
        LOG.info("Provision attempt %d/%d", attempt, settings.max_attempts)
        instance, ad, last_capacity_error = _try_launch(
            settings, compute_client,
            label="A1", event_prefix="",
            display_name=settings.vm_display_name,
            shape=settings.shape,
            boot_volume_size_in_gbs=settings.boot_volume_size_in_gbs,
            image_id=a1_image.id,
            availability_domains=ads, subnet_id=subnet_id,
            report=report, sleep_fn=sleep_fn,
            false_start_delay_seconds=300,
        )
        if instance is not None:
            pub_ip, priv_ip = get_instance_ips(
                compute_client, network_client,
                settings.compartment_id, instance.id,
            )
            LOG.info(
                "VM is RUNNING! OCID=%s PublicIP=%s PrivateIP=%s",
                instance.id, pub_ip, priv_ip,
            )
            report(
                "complete",
                f"VM is RUNNING in {ad}.",
                {
                    "instance_id": instance.id,
                    "availability_domain": ad or "",
                    "public_ip": pub_ip or "",
                    "private_ip": priv_ip or "",
                    "lifecycle_state": instance.lifecycle_state,
                },
            )
            write_step_summary(
                _format_summary(
                    "OCI Free Tier Ubuntu 24.04 ARM VM Created",
                    settings,
                    image_name=a1_image.display_name,
                    image_id=a1_image.id,
                    instance_id=instance.id,
                    availability_domain=ad,
                    lifecycle_state=instance.lifecycle_state,
                    public_ip=pub_ip,
                    private_ip=priv_ip,
                )
            )
            return 0
        if attempt < settings.max_attempts and settings.retry_delay_seconds > 0:
            LOG.info("Waiting %ds before next capacity retry...",
                     settings.retry_delay_seconds)
            sleep_fn(settings.retry_delay_seconds)

    err_detail = (last_capacity_error.message
                  if last_capacity_error else "Unknown capacity error")
    LOG.warning(
        "Out of host capacity after %d attempt(s) across %d AD(s): %s",
        settings.max_attempts, len(ads), err_detail,
    )
    report(
        "capacity_exhausted",
        f"All {settings.max_attempts} configured attempt cycle(s) "
        "hit capacity errors.",
        {"message": err_detail},
    )
    write_step_summary(
        _format_summary(
            "OCI Out of Host Capacity (Will Retry on Next Cycle)",
            settings,
            image_name=a1_image.display_name,
            image_id=a1_image.id,
            availability_domain=", ".join(ads),
            notes=f"All {settings.max_attempts} attempt(s) hit OCI "
                  f"capacity limits: `{err_detail}`",
        )
    )
    return 1 if settings.fail_on_no_capacity else 0


def main(argv: Sequence[str] | None = None) -> int:
    del argv
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    try:
        config = build_oci_config(os.environ)
        settings = load_settings(os.environ)
    except ValueError as exc:
        LOG.error("Configuration error: %s", exc)
        return 2

    compute_client = oci.core.ComputeClient(config)
    network_client = oci.core.VirtualNetworkClient(config)
    identity_client = oci.identity.IdentityClient(config)

    return provision(settings, compute_client, network_client, identity_client)


if __name__ == "__main__":
    sys.exit(main())
