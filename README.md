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
| **Networking** | Reuses your configured public subnet or creates a VCN, Internet Gateway, and subnet; allows inbound TCP port `22` |

> OCI Always Free ARM limits allow up to **4 OCPUs**, **24 GB RAM**, and **200 GB** total block/boot storage per tenancy, so `2 OCPU / 12 GB / 150 GB` fits cleanly within Always Free limits.

## Features

- **Idempotent**: Checks whether an active (non-terminated) instance with the configured display name (`oc-box-ubuntu-2404` by default) already exists and exits cleanly with its Public IP.
- **Multi-AD Capacity Retry**: Tries every Availability Domain in your home region and automatically retries on `Out of host capacity` errors.
- **Automatic Retries**: Runs every 15 minutes and makes up to three capacity attempts per run. It safely skips creation once an active instance with the configured name exists. You can also start a run manually from the Actions tab.

## Setup Instructions

### 1. Create an OCI API Key

1. Log in to the **Oracle Cloud Console**.
2. Open your **Profile** (top-right) → **My profile** (or **User Settings**) → **API keys** → **Add API key**.
3. Choose **Generate API key pair**, download the **Private Key** (`.pem`), and click **Add**.
4. Copy the configuration snippet shown by OCI (`user`, `tenancy`, `fingerprint`, `region`). This repo defaults to the Hyderabad region (`ap-hyderabad-1`); override it with the `OCI_REGION` repository variable if your OCI home region differs.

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
| `OCI_PRIVATE_KEY` | Yes | Full PEM contents of your OCI API private key (multiline PEM or base64-encoded PEM) |
| `SSH_PUBLIC_KEY` | Yes | OpenSSH public key (e.g. `ssh-ed25519 AAAA...`) for the `ubuntu` user |
| `OCI_KEY_PASSPHRASE` | No | Passphrase if your OCI private key is encrypted |

### 4. Optional Repository Variables

Under **Settings → Secrets and variables → Actions → Variables**, add or optionally override:

| Variable Name | Default | Description |
| --- | --- | --- |
| `OCI_REGION` | `ap-hyderabad-1` | OCI region identifier. Set this to your tenancy's home region if different. |
| `OCI_COMPARTMENT_ID` | `OCI_TENANCY_OCID` | Target compartment OCID if not using root compartment |
| `OCI_SUBNET_ID` | Auto-created | For your existing VCN, set its **public subnet OCID** here. Otherwise the workflow creates and uses its own VCN/subnet. |
| `OCI_AVAILABILITY_DOMAIN` | Auto-discovered | Optionally pin the exact AD name returned by OCI in your region; otherwise the workflow discovers and tries available ADs. |

## Running the Workflow

1. Make sure the workflow is on your repository's default branch; scheduled workflows only run from the default branch.
2. The workflow will retry automatically every 15 minutes. To start immediately, go to **Actions → Provision OCI Free Tier Ubuntu VM → Run workflow**.
3. Check the successful workflow run's **Summary** tab for the Public IP and SSH command:

```bash
ssh -i ~/.ssh/oci_oc_box ubuntu@<PUBLIC_IP>
```

### Using an Existing Hyderabad VCN

The VM must be launched into a subnet, not directly into a VCN. In **Settings → Secrets and variables → Actions → Variables**, set `OCI_SUBNET_ID` to the OCID of a **public subnet inside your VCN**. That subnet needs an Internet Gateway route, a public IP-enabled configuration, and an ingress rule allowing TCP port 22. Leave `OCI_AVAILABILITY_DOMAIN` unset to let the script discover the Hyderabad AD name; the AD identifier may include a tenancy-specific prefix, so do not copy Mumbai's AD value from other guides.

The schedule keeps running after the VM is created, but subsequent runs detect the existing instance and do not launch another. Disable the workflow in the Actions tab when you no longer want those no-op checks.

## Local Testing

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```
