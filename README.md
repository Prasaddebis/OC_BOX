# OC_BOX — Oracle Cloud Free Tier Ubuntu 24.04 VMs

OC_BOX hunts two Always Free VMs in Hyderabad: the main Ampere A1 box and the small Micro hunter box. It provides a live Flask dashboard, continuous retries, and optional Telegram notifications. A single-worker web service is designed to run on Render; GitHub Actions remains only for CI tests.

## VM specification

| Setting | A1 (main prize) | Micro (hunter box) |
| --- | --- | --- |
| OS image | Canonical Ubuntu 24.04 LTS, aarch64 | Canonical Ubuntu 24.04 LTS, x86 |
| Shape | `VM.Standard.A1.Flex` | `VM.Standard.E2.1.Micro` |
| CPU and memory | 2 OCPUs, 12 GB RAM | 1 OCPU, 1 GB RAM |
| Boot volume | 100 GB | 47 GB |
| Display name | `oc-box-ubuntu-2404` | `oc-box-micro` |
| Region | `ap-hyderabad-1` by default | same |

Boot volumes total 147 GB, inside the 200 GB Always Free storage pool.

Each cycle the provisioner checks for existing non-terminated VMs with those names (one OCI list call), tries the Micro first if it is not obtained yet, then tries the A1. No fault domain is specified, so Oracle may place each VM anywhere in the availability domain — the widest capacity pool. Image, availability-domain and subnet lookups are cached per process to reduce OCI API calls. On capacity errors it retries every 120 seconds by default; rate-limit (HTTP 429) responses use a separate 300-second backoff.

Getting the Micro does **not** complete provisioning: Telegram sends its public IP so the hunter can be migrated onto the Micro (which never sleeps), after which the Render service should be stopped. Until then, A1 hunting continues on Render. **Never run two hunters at the same time** — stop Render before starting the hunter on the Micro, or both could launch an A1. Once the A1 is found or created, the service stops retrying and Telegram sends its public IP. The public dashboard masks IPs and instance IDs; full details go to Telegram only.

## Deploy as a Render web service

1. Push this repository to GitHub and create a Render account.
2. In Render, choose **New → Blueprint**, select this repository, and apply the included `render.yaml`. Alternatively, create a Python web service with build command `pip install -r requirements.txt`, start command `gunicorn --workers 1 --threads 4 app:app`, and health check path `/healthz`.
3. Add the required OCI and SSH values in the Render service's **Environment** settings:

   | Variable | Required | Value |
   | --- | --- | --- |
   | `OCI_USER_OCID` | Yes | OCI user OCID |
   | `OCI_TENANCY_OCID` | Yes | OCI tenancy OCID |
   | `OCI_FINGERPRINT` | Yes | OCI API key fingerprint |
   | `OCI_REGION` | Yes | `ap-hyderabad-1` for Hyderabad |
   | `OCI_PRIVATE_KEY` | Yes* | Full OCI API private key PEM |
   | `SSH_PUBLIC_KEY` | Yes | Full OpenSSH public key for the VM's `ubuntu` user |
   | `OCI_KEY_PASSPHRASE` | No | Passphrase if the OCI API key is encrypted |
   | `OCI_COMPARTMENT_ID` | No | Compartment OCID; defaults to the tenancy OCID |
   | `OCI_SUBNET_ID` | No | Existing **public subnet** OCID; otherwise the script creates a VCN and subnet |
   | `OCI_AVAILABILITY_DOMAIN` | No | Pin one AD; otherwise ADs are discovered automatically |
   | `SERVICE_RETRY_DELAY_SECONDS` | No | Delay between full capacity cycles; defaults to `120` |
   | `RATE_LIMIT_DELAY_SECONDS` | No | Delay after OCI rate limiting; defaults to `300` |
   | `TRY_MICRO` | No | Also hunt the free Micro hunter box; defaults to `true` |
   | `VM_BOOT_VOLUME_GB` | No | A1 boot volume; defaults to `100` |
   | `MICRO_BOOT_VOLUME_GB` | No | Micro boot volume; defaults to `47` |
   | `MICRO_DISPLAY_NAME` | No | Micro VM name; defaults to `oc-box-micro` |
   | `TELEGRAM_BOT_TOKEN` | No | Telegram bot token for start and success notifications |
   | `TELEGRAM_CHAT_ID` | No | Telegram chat receiving notifications; set with the bot token |

   *For the private key, either set `OCI_PRIVATE_KEY` to the PEM contents, or add it as a Render secret file and set `OCI_PRIVATE_KEY_FILE` to that file's path. Do not set both.

4. Deploy the service. The dashboard at `/` shows live attempts, capacity failures, false starts, VM status, and recent activity. `/api/state` returns JSON, and `/healthz` is the health-check endpoint. Check the Render service logs for detailed OCI messages or configuration errors.
5. If desired and permitted by your hosting plan, configure an external uptime monitor to request `https://<your-service>.onrender.com/healthz`. Free hosting can sleep or be interrupted, so continuous uptime is not guaranteed; follow Render's current usage policies.

The web process is configured with **one Gunicorn worker** so only one in-process provisioning loop is started. The existing-instance check also prevents relaunching after a restart once OCI reports the VM.

## Networking

When using `OCI_SUBNET_ID`, use a public subnet with an Internet Gateway route, public IP assignment enabled, and an ingress rule allowing TCP port 22. Supply the subnet OCID—not the VCN OCID. Without it, OC_BOX creates or reuses its own VCN, Internet Gateway, route, security list, and subnet.

## SSH

Generate a key pair if needed:

```powershell
ssh-keygen -t ed25519 -C "oci-ubuntu-2404" -f "$env:USERPROFILE\.ssh\oci_oc_box"
Get-Content "$env:USERPROFILE\.ssh\oci_oc_box.pub"
```

Set the complete `.pub` line as `SSH_PUBLIC_KEY`. After provisioning, connect with:

```powershell
ssh -i "$env:USERPROFILE\.ssh\oci_oc_box" ubuntu@<PUBLIC_IP>
```

## Local tests

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```
