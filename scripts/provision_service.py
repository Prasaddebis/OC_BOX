from __future__ import annotations

import logging
import json
import time
from dataclasses import replace
from typing import Callable, Mapping
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import oci
from oci.exceptions import ServiceError

from .provision_vm import (
    ProvisionContext,
    build_oci_config,
    is_rate_limit_error,
    is_retryable_capacity_error,
    load_settings,
    provision,
)

LOG = logging.getLogger("oc_box.service")
ProgressCallback = Callable[[str, str, Mapping[str, str] | None], None]


def send_telegram_message(env: Mapping[str, str], message: str) -> None:
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = env.get("TELEGRAM_CHAT_ID", "").strip()
    if not token and not chat_id:
        return
    if not token or not chat_id:
        LOG.warning("Telegram notifications require both TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.")
        return

    request = Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=urlencode({"chat_id": chat_id, "text": message}).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=10) as response:
            result = json.loads(response.read().decode("utf-8"))
    except (OSError, TimeoutError, URLError, json.JSONDecodeError) as exc:
        LOG.warning("Telegram notification failed: %s", exc)
        return
    if not result.get("ok"):
        LOG.warning("Telegram rejected a notification: %s", result.get("description", "unknown error"))


def run_provisioning_service(
    env: Mapping[str, str],
    sleep_fn: Callable[[float], None] = time.sleep,
    progress_fn: ProgressCallback | None = None,
) -> None:
    config = build_oci_config(env)
    settings = load_settings(env)
    try:
        retry_delay_seconds = int(env.get("SERVICE_RETRY_DELAY_SECONDS", "120"))
    except ValueError as exc:
        raise ValueError("SERVICE_RETRY_DELAY_SECONDS must be an integer.") from exc
    if retry_delay_seconds < 1:
        raise ValueError("SERVICE_RETRY_DELAY_SECONDS must be at least 1.")
    try:
        rate_limit_delay_seconds = int(env.get("RATE_LIMIT_DELAY_SECONDS", "300"))
    except ValueError as exc:
        raise ValueError("RATE_LIMIT_DELAY_SECONDS must be an integer.") from exc
    if rate_limit_delay_seconds < 1:
        raise ValueError("RATE_LIMIT_DELAY_SECONDS must be at least 1.")

    settings = replace(
        settings,
        max_attempts=1,
        retry_delay_seconds=0,
        fail_on_no_capacity=True,
    )
    compute_client = oci.core.ComputeClient(config)
    network_client = oci.core.VirtualNetworkClient(config)
    identity_client = oci.identity.IdentityClient(config)
    # Shared cache: image/AD/subnet resolved once, not every cycle.
    context = ProvisionContext()
    if progress_fn is not None:
        progress_fn("running", "Authenticated with OCI; continuous provisioning started.", None)
    send_telegram_message(
        env,
        "OC_BOX is online: hunting the free Micro hunter box and the "
        "A1 2 OCPU / 12 GB VM.",
    )

    def report(event: str, message: str, details: Mapping[str, str] | None = None) -> None:
        if progress_fn is not None:
            progress_fn(event, message, details)
        if event == "complete" and details and details.get("instance_id"):
            public_ip = details.get("public_ip") or "Not available"
            send_telegram_message(
                env,
                f"OC_BOX A1 VM is ready.\nInstance: {details['instance_id']}\n"
                f"Public IP: {public_ip}\nSSH: ssh ubuntu@{public_ip}",
            )
        if event == "micro_complete" and details and details.get("instance_id"):
            public_ip = details.get("public_ip") or "Not available"
            send_telegram_message(
                env,
                f"OC_BOX Micro hunter box is ready.\n"
                f"Instance: {details['instance_id']}\n"
                f"Public IP: {public_ip}\nSSH: ssh ubuntu@{public_ip}\n"
                "Move the hunter onto the Micro, then stop the Render "
                "service. A1 hunting continues on Render until you do.",
            )

    cycle = 0
    while True:
        cycle += 1
        LOG.info("Starting provisioning cycle %d.", cycle)
        if progress_fn is not None:
            progress_fn("cycle", f"Starting provisioning cycle {cycle}.", None)
        try:
            result = provision(
                settings,
                compute_client,
                network_client,
                identity_client,
                progress_fn=report,
                context=context,
            )
        except ServiceError as exc:
            if not is_retryable_capacity_error(exc):
                raise
            delay = (
                rate_limit_delay_seconds
                if is_rate_limit_error(exc)
                else retry_delay_seconds
            )
            message = f"Retryable OCI error ({exc.status}/{exc.code}): {exc.message}"
            LOG.warning("%s Retrying in %d seconds.", message, delay)
            if progress_fn is not None:
                progress_fn("capacity", message, {"status": str(exc.status), "code": exc.code or ""})
            sleep_fn(delay)
            continue
        if result == 0:
            LOG.info("Provisioning is complete; the service will not launch another VM.")
            return

        if progress_fn is not None:
            progress_fn(
                "retry",
                f"OCI capacity unavailable; retrying in {retry_delay_seconds} seconds.",
                None,
            )
        LOG.warning(
            "OCI capacity is unavailable. Retrying in %d seconds.",
            retry_delay_seconds,
        )
        sleep_fn(retry_delay_seconds)
