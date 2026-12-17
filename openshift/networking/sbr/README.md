# Install a second source-based routing CNI plugin

Use [install.py](install.py) to add `/var/lib/cni/bin/sbr-v110` on the
current Linux amd64 nodes of one OpenShift MachineSet. The installer leaves
the platform-managed `sbr` in place. Only networks explicitly selecting
`sbr-v110` use the new binary.

This is useful when the bundled plugin predates
[static gateways and source hints](https://github.com/containernetworking/plugins/pull/1217).
It does not install DHCP, create network attachments or change live routes.

## Run from this directory

Requires Python 3.11+, `oc` and `curl` (unless using `--archive`). Use an
explicit kubeconfig and the cluster's normal proxy environment. The preflight
reads Machines, MachineSets, Nodes, Pods and ResourceClaims. Installation
requires permission to run a temporary privileged DaemonSet in `kube-system`
and execute commands in its pods.

```bash
export KUBECONFIG=/path/to/kubeconfig
oc get machinesets.machine.openshift.io -n openshift-machine-api
export MACHINESET=your-gpu-machineset

# Read-only: check the API server, target membership and resource requests.
python3 install.py --kubeconfig "$KUBECONFIG" --machineset "$MACHINESET"

# After confirming the GPUs and NICs are idle:
python3 install.py --kubeconfig "$KUBECONFIG" --machineset "$MACHINESET" --apply
```

For an offline run, add `--archive /path/to/cni-plugins-linux-amd64-v1.10.0.tgz`
to the install command. The installer checks the [upstream release](https://github.com/containernetworking/plugins/releases/tag/v1.10.0)
archive and the extracted binary against pinned SHA-256 values. It streams
only `sbr` to each installer pod. Nodes need access to the pinned UBI image.

## Scope and verification

- The MachineSet label belongs to Machines. The installer checks owner UIDs,
  running Machine references, Node UIDs, readiness and desired replica count.
  It generates DaemonSet affinity from that snapshot rather than assuming a
  hardware label uniquely identifies the pool.
- The idle check conservatively blocks on extended resources, secondary
  networks or claims on active target or unscheduled pods, and on any
  ResourceClaims in the cluster. It cannot detect host processes or reserve
  devices. Confirm hardware usage separately.
- The installer checks the managed binary's checksum before and after each
  installation. An identical executable is reusable. A conflicting file or
  symlink stops installation. Expect `sbr: OK`, `sbr-v110: OK` and
  `CNI sbr plugin v1.10.0` for each node.
- The temporary DaemonSet is removed on normal completion or a handled
  failure. After an interruption, check the printed DaemonSet name in
  `kube-system` and clean up that installer if necessary. Completed node
  installations persist. Rerun for partial installs or replacement nodes.

## Multus example

Use this as a **chained** plugin after an interface plugin with IPAM. Replace
the documentation address with the approved gateway for that attachment.

```json
{
  "type": "sbr-v110",
  "gateways": ["192.0.2.1"],
  "addSourceHints": true
}
```

`addSourceHints` adds preferred source addresses to connected subnet routes
in the main table. It does not retain arbitrary default routes. The earlier
custom keys `gateway` and `preserveDefaultRoutes` are not the upstream API.

For rollback, move consumers off `sbr-v110` and complete network teardown
before removing the added binary using your node maintenance procedure.
Do not remove the managed `sbr`.
