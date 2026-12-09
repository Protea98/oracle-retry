"""Turbo retry: keeps trying to create the free Oracle server every 60 seconds.

Each GitHub Actions run loops for ~14 minutes (about 14 attempts); a new run starts every 15 minutes,
so it tries around the clock. Only tries 2 OCPU / 12 GB.
Stops for good (disables its own workflow) once the server exists. Never prints keys or tokens.
"""
import base64
import os
import pathlib
import re
import subprocess
import sys
import time

import oci

NAME = "agents-server"
SHAPE = "VM.Standard.A1.Flex"
SIZES = [(2, 12)]
ROOT = pathlib.Path(__file__).resolve().parent
LOOP_SECONDS = 14 * 60
GAP = 150  # Oracle throttles calls closer than ~2 minutes apart


KEYS = ("user", "fingerprint", "tenancy", "region")


def fix_pem(raw):
    """Rebuilds a private key whose line breaks were lost (pasted as one line)."""
    raw = raw.replace("\r", "").strip()
    m = re.search(r"-----BEGIN ([A-Z ]*PRIVATE KEY)-----(.*?)-----END \1-----", raw, re.S)
    if not m:
        return None
    body = re.sub(r"\s+", "", m.group(2))
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return f"-----BEGIN {m.group(1)}-----\n" + "\n".join(lines) + f"\n-----END {m.group(1)}-----\n"


def load_config():
    """Builds the OCI config from the secrets, whatever the paste format. Prints names only, never values."""
    raw_cfg, raw_key = os.environ.get("OCI_CONFIG", ""), os.environ.get("OCI_KEY", "")
    if "PRIVATE KEY" in raw_cfg and "PRIVATE KEY" not in raw_key:
        print("Note: OCI_CONFIG and OCI_KEY look swapped; using them the other way round.")
        raw_cfg, raw_key = raw_key, raw_cfg
    values = {}
    for k in KEYS:
        m = re.search(rf"(?<![a-z_]){k}\s*=\s*(\S+)", raw_cfg, re.I)
        if m:
            values[k] = m.group(1)
    pem = fix_pem(raw_key)
    missing = [k for k in KEYS if k not in values]
    tok, gem = os.environ.get("SERVER_GITHUB_TOKEN", "").strip(), os.environ.get("GEMINI_KEY", "").strip()
    print(f"Token check: SERVER_GITHUB_TOKEN {'looks OK' if tok.startswith(('github_pat_', 'ghp_')) else 'LOOKS WRONG'};"
          f" GEMINI_KEY {'set' if len(gem) >= 30 else 'LOOKS WRONG'}")
    print(f"Config check: found {sorted(values)}; missing {missing}; "
          f"private key {'OK' if pem else 'NOT FOUND'} (OCI_KEY is {len(raw_key)} characters)")
    if missing or not pem:
        print("Fix the secrets in Settings -> Secrets and variables -> Actions, then the next run will pick them up.")
        sys.exit(1)
    cfg_dir = pathlib.Path.home() / ".oci"
    cfg_dir.mkdir(exist_ok=True)
    key_path = cfg_dir / "key.pem"
    key_path.write_text(pem)
    key_path.chmod(0o600)
    cfg = {**values, "key_file": str(key_path)}
    oci.config.validate_config(cfg)
    return cfg


def user_data():
    tpl = (ROOT / "cloud-init.yaml").read_text()
    tpl = tpl.replace("PASTE_GITHUB_TOKEN_HERE", os.environ["SERVER_GITHUB_TOKEN"].strip())
    tpl = tpl.replace("PASTE_GEMINI_KEY_HERE", os.environ["GEMINI_KEY"].strip())
    return base64.b64encode(tpl.encode()).decode()


def start_next_run():
    # Hand over to a fresh run straight away, so retries never stop even if GitHub's timer is late.
    subprocess.run(["gh", "workflow", "run", "oracle-retry.yml", "--ref", "main"], check=False)


def disable_self():
    subprocess.run(["gh", "workflow", "disable", "oracle-retry.yml"], check=False)


def main():
    cfg = load_config()
    tenancy = cfg["tenancy"]
    compute = oci.core.ComputeClient(cfg)
    net = oci.core.VirtualNetworkClient(cfg)
    ident = oci.identity.IdentityClient(cfg)

    # Already have it? Then we're done.
    for inst in oci.pagination.list_call_get_all_results(compute.list_instances, tenancy).data:
        if inst.display_name == NAME and inst.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            print(f"Server already exists ({inst.lifecycle_state}). Disabling retries.")
            disable_self()
            return

    ad = ident.list_availability_domains(tenancy).data[0].name
    vcn = next(v for v in net.list_vcns(tenancy).data if v.display_name == "agents-vcn")
    subnet = next(s for s in net.list_subnets(tenancy, vcn_id=vcn.id).data if "public" in s.display_name.lower())
    images = compute.list_images(tenancy, operating_system="Canonical Ubuntu", shape=SHAPE,
                                 sort_by="TIMECREATED", sort_order="DESC").data
    image = next(i for i in images if "24.04" in i.display_name and "Minimal" not in i.display_name)

    deadline = time.time() + LOOP_SECONDS
    attempt = 0
    while time.time() < deadline:
        attempt += 1
        for ocpus, mem in SIZES:
            details = oci.core.models.LaunchInstanceDetails(
                availability_domain=ad,
                compartment_id=tenancy,
                display_name=NAME,
                shape=SHAPE,
                shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=ocpus, memory_in_gbs=mem),
                source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=image.id),
                create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=subnet.id, assign_public_ip=True),
                metadata={"user_data": user_data()},
            )
            try:
                compute.launch_instance(details)
                print(f"SUCCESS on attempt {attempt}: created {NAME} with {ocpus} OCPU / {mem} GB. Disabling retries.")
                disable_self()
                return
            except oci.exceptions.ServiceError as e:
                msg = str(e.message).lower()
                if "capacity" in msg:
                    print(f"Attempt {attempt}: no capacity for {ocpus} OCPU / {mem} GB")
                    continue
                if e.status == 429:
                    print(f"Attempt {attempt}: Oracle says slow down; waiting 3 minutes")
                    time.sleep(180)
                    break
                if "limit" in msg:
                    print(f"Attempt {attempt}: service limit reached ({e.code}); server may already exist")
                    sys.exit(1)
                print(f"Oracle error {e.status}: {e.code}")
                sys.exit(1)
        time.sleep(GAP)
    print(f"No capacity after {attempt} attempts this run; starting the next run now.")
    start_next_run()

if __name__ == "__main__":
    main()
