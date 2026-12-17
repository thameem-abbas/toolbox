"""One-shot installation of upstream SBR v1.10.0 on an OpenShift MachineSet."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import uuid


URL = ("https://github.com/containernetworking/plugins/releases/download/"
       "v1.10.0/cni-plugins-linux-amd64-v1.10.0.tgz")
ARCHIVE_SHA = "ce8603d6a1bd448efba5bd6dc44f38dce349f821aa57e1bb354b52628ebf1853"
BINARY_SHA = "cb48510e88b1e5c0479212e0a82149bd8a73031a37c271f3f7a8391a6df5f218"
IMAGE = ("registry.access.redhat.com/ubi9/ubi-minimal@sha256:"
         "08d4c70f1baf6537a0728656cf7942d561e74a35916509d205b6519861266352")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def binary(archive):
    with tempfile.TemporaryDirectory() as tmp:
        if archive is None:
            archive = Path(tmp) / "plugins.tgz"
            subprocess.run(["curl", "-fsSL", "--proto", "=https", "--max-time",
                            "180", URL, "-o", str(archive)], check=True)
        with archive.open("rb") as f:
            require(hashlib.file_digest(f, "sha256").hexdigest() == ARCHIVE_SHA,
                    "CNI release archive checksum mismatch")
            f.seek(0)
            with tarfile.open(fileobj=f, mode="r:gz") as bundle:
                member = bundle.getmember("./sbr")
                require(member.isfile(), "Expected a regular sbr file")
                blob = bundle.extractfile(member).read()
        require(hashlib.sha256(blob).hexdigest() == BINARY_SHA,
                "SBR binary checksum mismatch")
        return blob


def members(oc, machineset):
    def read(resource, *args):
        return json.loads(oc("get", resource, *args, "-n", "openshift-machine-api",
                             "-o", "json"))

    ms = read("machinesets.machine.openshift.io", machineset)
    machines = read("machines.machine.openshift.io", "-l",
                    "machine.openshift.io/cluster-api-machineset=" + machineset)
    target = {}
    for machine in machines["items"]:
        meta, status = machine["metadata"], machine["status"]
        owned = any(owner["kind"] == "MachineSet" and owner["uid"] == ms["metadata"]["uid"]
                    for owner in meta.get("ownerReferences", []))
        require(owned and not meta.get("deletionTimestamp") and status["phase"] == "Running",
                f"Unstable membership: {meta['name']}")
        ref = status["nodeRef"]
        node = json.loads(oc("get", "node", ref["name"], "-o", "json"))
        ready = any(c["type"] == "Ready" and c["status"] == "True"
                    for c in node["status"]["conditions"])
        require(ready and node["metadata"]["uid"] == ref["uid"]
                and not node["metadata"].get("deletionTimestamp")
                and node["status"]["nodeInfo"]["architecture"] == "amd64",
                f"Missing, replaced, unready or non-amd64 node: {ref['name']}")
        target[ref["name"]] = ref["uid"]
    require(not ms["metadata"].get("deletionTimestamp") and target
            and len(target) == len(machines["items"]) == ms["spec"]["replicas"],
            "Empty or changing MachineSet")
    return target


def check_idle(oc, nodes):
    for pod in json.loads(oc("get", "pods", "-A", "-o", "json"))["items"]:
        spec, meta = pod["spec"], pod["metadata"]
        if spec.get("nodeName") and spec["nodeName"] not in nodes:
            continue
        if pod["status"]["phase"] in ("Succeeded", "Failed"):
            continue
        busy = (spec.get("resourceClaims") or
                meta.get("annotations", {}).get("k8s.v1.cni.cncf.io/networks"))
        for container in spec["containers"] + spec.get("initContainers", []):
            resources = container.get("resources", {})
            busy = busy or resources.get("claims") or any(
                "/" in key for field in ("requests", "limits")
                for key in resources.get(field, {}))
        require(not busy, f"Check resource use: {meta['namespace']}/{meta['name']}")
    claims = json.loads(oc("get", "resourceclaims", "-A", "-o", "json"))
    require(not claims["items"], "ResourceClaims present; cannot establish idle state")


def daemonset(name, nodes):
    labels = {"app": name}
    # Machines carry the MachineSet label; Nodes need not. Each field term
    # matches one name from the verified snapshot, never a similarly named pool.
    terms = [{"matchFields": [{"key": "metadata.name", "operator": "In", "values": [n]}]}
             for n in sorted(nodes)]
    spec = {
        "automountServiceAccountToken": False,
        "terminationGracePeriodSeconds": 2,
        "affinity": {"nodeAffinity": {
            "requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": terms}}},
        "containers": [{
            "name": "install", "image": IMAGE, "command": ["sleep", "240"],
            "securityContext": {"runAsUser": 0, "privileged": True,
                                "readOnlyRootFilesystem": True},
            "volumeMounts": [{"name": "cni", "mountPath": "/cni"}],
        }],
        "volumes": [{"name": "cni", "hostPath": {
            "type": "Directory", "path": "/var/lib/cni/bin"}}],
    }
    return {"apiVersion": "apps/v1", "kind": "DaemonSet", "metadata": {"name": name},
            "spec": {"selector": {"matchLabels": labels},
                     "template": {"metadata": {"labels": labels}, "spec": spec}}}


CHECK = '''
cd /cni
test -x sbr
test ! -L sbr-v110
if test -e sbr-v110; then
    test -f sbr-v110 && test -x sbr-v110 || exit 1
    echo "$1  sbr-v110" | sha256sum -c - >&2
fi
sha256sum sbr
'''

INSTALL = '''
cd /cni
echo "$2" | sha256sum -c -
if test -e sbr-v110; then
    cat >/dev/null
else
    f=$(mktemp .sbr-v110.XXXXXX)
    trap 'unlink "$f"' EXIT
    cat >"$f"
    echo "$1  $f" | sha256sum -c -
    chmod 0755 "$f"
    ln -T "$f" sbr-v110
fi
test ! -L sbr-v110
test -x sbr-v110
echo "$1  sbr-v110" | sha256sum -c -
echo "$2" | sha256sum -c -
./sbr-v110 </dev/null 2>&1 | grep -F 'plugin v1.10.0'
'''


def install(oc, args, nodes, blob):
    name = "sbr-v110-install-" + uuid.uuid4().hex[:10]

    def run(*argv, data=None):
        return oc("-n", "kube-system", *argv, data=data)

    print("Temporary DaemonSet:", name, flush=True)
    manifest = json.dumps(daemonset(name, nodes)).encode()
    ds = json.loads(run("create", "-f", "-", "-o", "json", data=manifest))
    uid = ds["metadata"]["uid"]
    try:
        run("rollout", "status", "ds/" + name, "--timeout=60s")
        pods = json.loads(run("get", "pods", "-l", "app=" + name, "-o", "json"))["items"]
        require(sorted(p["spec"]["nodeName"] for p in pods) == sorted(nodes),
                "Installer pod membership mismatch")
        originals = {}
        for pod in pods:
            meta = pod["metadata"]
            require(any(o["uid"] == uid for o in meta["ownerReferences"]),
                    "Unexpected installer pod owner")
            originals[meta["name"]] = run("exec", meta["name"], "--", "sh", "-ec",
                                           CHECK, "check", BINARY_SHA).strip()
        for pod in pods:
            require(members(oc, args.machineset) == nodes, "MachineSet changed")
            check_idle(oc, nodes)
            p = pod["metadata"]["name"]
            print(pod["spec"]["nodeName"], run("exec", "-i", p, "--", "sh", "-ec",
                  INSTALL, "install", BINARY_SHA, originals[p], data=blob), flush=True)
    finally:
        require(run("get", "ds", name, "-o", "jsonpath={.metadata.uid}") == uid,
                "Installer identity changed; inspect before cleanup")
        print(run("delete", "ds", name, "--cascade=foreground", "--wait=true",
                  "--timeout=60s"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--machineset", required=True)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--archive", type=Path, help="Local upstream Linux amd64 release archive")
    parser.add_argument("--apply", action="store_true", help="Install after read-only preflight")
    args = parser.parse_args()

    def oc(*argv, data=None):
        return subprocess.check_output(["oc", "--kubeconfig=" + str(args.kubeconfig),
                                        "--request-timeout=90s", *argv], input=data).decode()

    print("Server:", oc("whoami", "--show-server").strip())
    nodes = members(oc, args.machineset)
    print(args.machineset, ":", ", ".join(sorted(nodes)))
    check_idle(oc, nodes)
    if not args.apply:
        print("Read-only preflight passed. Confirm hardware is idle before --apply.")
        return
    blob = binary(args.archive)
    require(members(oc, args.machineset) == nodes, "MachineSet changed")
    check_idle(oc, nodes)
    install(oc, args, nodes, blob)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.CalledProcessError, OSError, KeyError,
            ValueError, tarfile.TarError) as error:
        sys.exit(str(error))
