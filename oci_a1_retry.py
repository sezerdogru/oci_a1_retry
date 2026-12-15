import os
import sys
import time
import random

import oci
import requests

TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT = os.environ["TG_CHAT"]
SSH_KEY = os.environ["SSH_PUB"].strip()

INSTANCE_NAME = "flow-a1"
SIZES = [(4, 24), (2, 12)]   # (OCPU, GB), sırayla denenir
BOOT_GB = 100
SHAPE = "VM.Standard.A1.Flex"
RUN_SECONDS = 24 * 60        # bir çalışmada en fazla 24 dk dener


def tg(text: str) -> None:
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT, "text": text},
            timeout=15,
        )
    except requests.RequestException:
        pass


def mark_done() -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write("done=true\n")


config = {
    "user": os.environ["OCI_USER"],
    "key_file": "oci_key.pem",
    "fingerprint": os.environ["OCI_FINGERPRINT"],
    "tenancy": os.environ["OCI_TENANCY"],
    "region": os.environ["OCI_REGION"],
}
oci.config.validate_config(config)
tenancy = config["tenancy"]

identity = oci.identity.IdentityClient(config)
compute = oci.core.ComputeClient(config)
network = oci.core.VirtualNetworkClient(config)

# Zaten oluşturulmuş mu?
existing = [
    i for i in compute.list_instances(tenancy, display_name=INSTANCE_NAME).data
    if i.lifecycle_state not in ("TERMINATED", "TERMINATING")
]
if existing:
    tg("A1 instance zaten var, tekrar deneme durduruldu.")
    mark_done()
    sys.exit(0)

ads = [a.name for a in identity.list_availability_domains(tenancy).data]
image = compute.list_images(
    tenancy,
    operating_system="Canonical Ubuntu",
    operating_system_version="24.04",
    shape=SHAPE,
    sort_by="TIMECREATED",
    sort_order="DESC",
).data[0]
def find_subnet():
    comps = [tenancy] + [
        c.id
        for c in oci.pagination.list_call_get_all_results(
            identity.list_compartments,
            tenancy,
            compartment_id_in_subtree=True,
            access_level="ACCESSIBLE",
        ).data
        if c.lifecycle_state == "ACTIVE"
    ]
    for comp in comps:
        for s in network.list_subnets(comp).data:
            if not s.prohibit_public_ip_on_vnic and s.lifecycle_state == "AVAILABLE":
                return s
    return None


subnet = find_subnet()
if subnet is None:
    tg("Public subnet bulunamadi. Konsolda VCN Wizard ile VCN olustur.")
    sys.exit(1)

deadline = time.time() + RUN_SECONDS
attempt = 0
while time.time() < deadline:
    attempt += 1
    for ad in ads:
        for ocpus, mem in SIZES:
            details = oci.core.models.LaunchInstanceDetails(
                availability_domain=ad,
                compartment_id=tenancy,
                shape=SHAPE,
                shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                    ocpus=ocpus, memory_in_gbs=mem
                ),
                display_name=INSTANCE_NAME,
                source_details=oci.core.models.InstanceSourceViaImageDetails(
                    image_id=image.id, boot_volume_size_in_gbs=BOOT_GB
                ),
                create_vnic_details=oci.core.models.CreateVnicDetails(
                    subnet_id=subnet.id, assign_public_ip=True
                ),
                metadata={"ssh_authorized_keys": SSH_KEY},
            )
            try:
                inst = compute.launch_instance(details).data
                oci.wait_until(
                    compute,
                    compute.get_instance(inst.id),
                    "lifecycle_state",
                    "RUNNING",
                )
                va = compute.list_vnic_attachments(
                    tenancy, instance_id=inst.id
                ).data[0]
                ip = network.get_vnic(va.vnic_id).data.public_ip
                tg(f"OLUSTURULDU ({ocpus} OCPU / {mem} GB)\nssh ubuntu@{ip}")
                mark_done()
                sys.exit(0)
            except oci.exceptions.ServiceError as e:
                msg = (e.message or "").lower()
                if e.status == 429:
                    time.sleep(120)
                elif e.status == 500 or "capacity" in msg:
                    print(f"[{attempt}] kapasite yok ({ocpus}/{mem})")
                else:
                    detail = (
                        f"{e.status} {e.code} | op={e.operation_name} | "
                        f"svc={e.target_service} | req={e.request_id} | {e.message}"
                    )
                    print(detail)
                    tg(f"Hata, deneme durdu: {detail}")
                    sys.exit(1)
            time.sleep(random.uniform(3, 8))
    time.sleep(60)

print("Bu tur bitti, kapasite bulunamadı.")