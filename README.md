# OC_BOX — Oracle Cloud Free Tier Ubuntu 24.04 ARM VM via GitHub Actions

Idempotent GitHub Actions automation to provision an Oracle Cloud Infrastructure (OCI) **Always Free** Ampere ARM virtual machine using the official OCI Python SDK.

## Default VM Specification

| Setting | Value |
| --- | --- |
| **OS Image** | `Canonical Ubuntu` `24.04` LTS (`aarch64`, auto-resolved to latest in region) |
| **Shape** | `VM.Standard.A1.Flex` (Ampere ARM) |
| **CPU** | `2` OCPUs |
| **Memory** | `12` GB RAM |
| **Boot Volume** | `150` GB |
| **Networking** | Auto-creates/reuses a VCN (`oc-box-vcn`), Internet Gateway (`oc-box-igw`), public regional subnet (`oc-box-subnet`), and opens TCP port `22` (plus optional extra ports) |

> OCI Always Free ARM limits allow up to **4 OCPUs**, **24 GB RAM**, and **200 GB** total block/boot storage per tenancy, so `2 OCPU / 12 GB / 150 GB` fits cleanly within Always Free limits.

## Features

- **Idempotent**: Checks whether an active (non-terminated) instance with the configured display name (`oc-box-ubuntu-2404` by default) already exists and exits cleanly with its Public IP.
- **Multi-AD Capacity Retry**: Tries every Availability Domain in your home region and automatically retries on `Out of host capacity` errors.
- **Scheduled + Manual Runs**: Runs every 15 minutes via `schedule` (skips cleanly if secrets aren't configured yet, and exits `0` on capacity exhaustion during scheduled runs) plus manual `workflow_dispatch` with customizable inputs and `dry_run` mode.

## Setup Instructions

### 1. Create an OCI API Key

1. Log in to the **Oracle Cloud Console**.
2. Open your **Profile** (top-right) → **My profile** (or **User Settings**) → **API keys** → **Add API key**.
3. Choose **Generate API key pair**, download the **Private Key** (`.pem`), and click **Add**.
4. Copy the configuration snippet shown by OCI (`user`, `tenancy`, `fingerprint`, `region`).

### 2. Generate an SSH Key Pair (if you don't already have one)

```bash
ssh-keygen -t ed25519 -C "oci-ubuntu-2404" -f ~/.ssh/oci_oc_box
```

Copy the contents of `~/.ssh/oci_oc_box.pub` for `SSH_PUBLIC_KEY`.

### 3. Add GitHub Repository Secrets

In your GitHub repository, go to **Settings → Secrets and variables → Actions → Secrets** and add:

| Secret Name | Required | Description |
| --- | --- | --- |
| `OCI_USER_OCID` | Yes | Your OCI User OCID (`ocid1.user.oc1..…`) |
| `OCI_TENANCY_OCID` | Yes | Your OCI Tenancy OCID (`ocid1.tenancy.oc1..…`) |
| `OCI_FINGERPRINT` | Yes | API key fingerprint (`aa:bb:cc:…`) |
| `OCI_REGION` | Yes | Your OCI home region identifier (e.g. `us-ashburn-1`, `eu-frankfurt-1`, `ap-mumbai-1`) |
| `OCI_PRIVATE_KEY` | Yes | Full PEM contents of your OCI API private key (multiline PEM or base64-encoded PEM) |
| `SSH_PUBLIC_KEY` | Yes | OpenSSH public key (e.g. `ssh-ed25519 AAAA...`) for the `ubuntu` user |
| `OCI_KEY_PASSPHRASE` | No | Passphrase if your OCI private key is encrypted |

### 4. Optional Repository Variables

Under **Settings → Secrets and variables → Actions → Variables**, you can optionally override defaults for scheduled runs:

| Variable Name | Default | Description |
| --- | --- | --- |
| `OCI_COMPARTMENT_ID` | `OCI_TENANCY_OCID` | Target compartment OCID if not using root compartment |
| `OCI_SUBNET_ID` | Auto-created | Existing public subnet OCID to reuse instead of auto-creating `oc-box-vcn` / `oc-box-subnet` |
| `OCI_AVAILABILITY_DOMAIN` | All ADs in region | Pin a specific AD (e.g. `Uocm:US-ASHBURN-AD-1`) |
| `OCI_IMAGE_ID` | Latest Ubuntu 24.04 | Pin a specific image OCID |
| `VM_DISPLAY_NAME` | `oc-box-ubuntu-2404` | Instance display name |
| `VM_OCPUS` | `2` | OCPU count |
| `VM_MEMORY_GB` | `12` | RAM in GB |
| `VM_BOOT_VOLUME_GB` | `150` | Boot volume size in GB |
| `OPEN_TCP_PORTS` | `""` | Extra comma-separated inbound TCP ports (e.g. `80,443`); port `22` is always open |
| `MAX_ATTEMPTS` | `3` | Retry attempts per run |
| `RETRY_DELAY_SECONDS` | `60` | Delay between attempts in seconds |

## Running the Workflow

1. Go to **Actions → Provision OCI Free Tier Ubuntu VM**.
2. Click **Run workflow** (tip: run once with **`dry_run = true`** to verify your credentials, region, and Canonical Ubuntu 24.04 ARM image lookup).
3. Run with `dry_run = false` to launch the VM, or let the 15-minute `schedule` keep retrying automatically until Oracle capacity becomes available.
4. Once created, check the workflow run's **Summary** tab for the Public IP and SSH command:

```bash
ssh -i ~/.ssh/oci_oc_box ubuntu@<PUBLIC_IP>
```

5. After the VM is running, you can optionally remove or comment out the `schedule:` block in `.github/workflows/provision-oci-vm.yml` (or disable the workflow in the GitHub Actions UI).

## Local Testing

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```
