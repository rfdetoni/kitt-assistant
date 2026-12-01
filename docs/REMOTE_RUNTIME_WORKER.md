# Dedicated remote runtime worker (opt-in)

This service is distinct from `kitt remote`, which is the paired session UI.
It accepts one operator-configured runtime ID and a dedicated scratch directory,
uses Docker or Podman (prefer rootless), and does not mount the Assistant's
normal workspace, credentials, daemon socket or control database. It requires
a locally available image pinned by digest with a working `sleep infinity`.

```sh
# Set KITT_REMOTE_RUNTIME_TOKEN to a unique high-entropy secret on both hosts.
python -m kitt.remote.runtime_worker \
  --state-dir /path/to/dedicated-worker \
  --runtime-id lab \
  --image alpine@sha256:<actual-local-image-digest>
```

The Agent REMOTE config uses endpoint `http://127.0.0.1:7348` for a local worker
or an SSH-tunneled loopback connection, runtime_id `lab`, and token_env
`KITT_REMOTE_RUNTIME_TOKEN`. For direct private-network access configure a
private IPv4 bind, a trusted TLS cert and key and HTTPS on the Agent. No public
or unauthenticated listener is supported. The image and resource caps are fixed
by the operator; requests cannot choose host paths, network access, or override
caps. Each worker has one runtime and one token, not a multi-tenant service.

The authenticated runtime endpoints match Agent provision/attach/execute/pause/
resume/health/snapshot/terminate. Container commands run with all Linux
capabilities dropped, no-new-privileges, read-only rootfs and no network. The
scratch directory and a 32 MiB tmpfs are writable; do not use a directory with
credentials. Containers are not a substitute for a VM when executing hostile
code. Physical engine, OS and filesystem behavior must be validated locally.

Blob transport uses authenticated PUT/GET/HEAD
`/v1/runtimes/lab/blobs/<sha256>` with raw bytes, 8 MiB per blob, 128 MiB/128
entries total. Send SHA-256 in the route. HEAD validates an existing blob so
the caller can skip retransmission; PUT verifies the complete digest before
atomic publication. The cache is mounted read-only at /mnt/kitt/cache. The
worker token grants access to all blobs for this dedicated runtime. No
automatic cross-tenant sharing, eviction, scheduler or remote metadata import.
Operator must clean cache after stopping worker/containers. Zstd framing in
Agent is a separate codec; this HTTP interface uses raw bytes.

A crash/timeout can retain a durable Agent operation fence. Do not retry
uncertain effects, or delete the state database while an operation may still
run. Inspect the worker container and recover locally before starting again.
Tests exercise HTTP authentication, the fixed policy and blob integrity with
mocked engine execution; actual Docker/Podman and TLS need lab validation.

## Resource-aware operator selection

The authenticated capacity action reports configured CPU, RAM, PID and GPU
limits, binding state, and host CPU/RAM availability. Busy or uncertain
workers are not candidates. The Assistant local IPC computer.auto_provision
accepts up to eight explicitly configured worker endpoints and a requested
minimum resource vector (cpu_millis, memory_bytes, pids_limit, gpu_count),
plus a digest-pinned image. It chooses the least excess configured GPU/RAM/CPU
capacity and dispatches provision exactly once; a concurrent reservation can
still fail and is never automatically replayed elsewhere. Each token comes
from a KITT_REMOTE_RUNTIME_TOKEN environment reference.

Docker workers may opt in to --gpu-count N (0..16). This is an operator
reservation and Docker engine request, not a VRAM measurement or automatic
GPU discovery. Podman GPU is not enabled. Validate NVIDIA/container support
and actual capacity in the lab. Artifact push/pull IPC actions require the
Agent version containing the matching operator RPC methods.

The authenticated remote web workspace now has a COMPUTER inspector for
read-only session runtime status. It returns only backend, state, runtime ID
and update time. Provisioning, recovery, artifact transfer and execution
remain operator IPC operations, never remote web actions. Rune's independent
control-center bridge is not granted access to session data.

## Coordinated release lock alignment

Native Assistant and HUD locks pin Protocol 0.14.3 and Memory 0.10.3.
The Python Assistant lock pins Agent 0.89.13 and Protocol 0.14.3 at
the same immutable Protocol revision as the native and HUD locks. Rust workspace minimum is now 1.89 because of SQLite/UUID.

## Physical GPU admission, metrics and cache maintenance

GPU-enabled workers probe NVIDIA UUIDs and free/total VRAM using a bounded
`nvidia-smi` call on demand. Unavailable/invalid discovery is fail-closed.
`--gpu-min-free-bytes` sets a per-device floor; the pool's resource vector
may additionally request `gpu_min_free_bytes`. The worker rechecks CPU/RAM/GPU
capacity while holding its provision lock, and sends explicit selected UUIDs
to Docker. No background GPU polling. This covers NVIDIA Docker hosts;
AMD/Intel, Podman GPU, Docker Desktop VM capacity and cross-worker GPU
exclusivity are not established. Free VRAM is an admission observation,
not a driver-enforced VRAM quota.

Authenticated `POST .../metrics` returns bounded process-local execution
counts, aggregate execution time, bytes uploaded/downloaded, cache hits,
uptime and cache usage. `POST .../cache_prune` with min_age_seconds
(3600..31536000) removes only old content-addressed blobs while the worker
is unbound and has no active operation. Successful cache accesses refresh
mtime. No eviction while a container may use the cache and no resident
cleanup daemon. Counters reset on worker restart.

The resource pool can set agent_execute=true explicitly for the new
approval-bound Agent computer.run capability; it remains disabled by default.

## Optional JSON transport compression

Set `transport_zstd: true` in the operator's remote runtime or pool
configuration after upgrading both Agent and worker. The client requests
Zstd and compresses JSON of at least 1 KiB only if smaller, at level 1.
The worker accepts one bounded Zstd frame for authenticated JSON POST
requests and compresses successful JSON responses only upon explicit
negotiation. Request wire/decoded limits remain 64 KiB at the worker;
response limits remain 1 MiB. Unknown-size, truncated, concatenated and
oversized frames are rejected. There is no retry after a failed request.
Content-addressed blobs continue to use identity streaming.


## Substrate-inspired bounded activation and migration safety

The local operator's `computer.auto_provision` accepts optional integer
`park_seconds` (0..15, default 0). After the initial capacity probe, only
temporary saturation may trigger another capacity probe. Two calls may park
concurrently; there is no durable queue, background process or retry of
provision, and the worker's reservation remains authoritative. The time budget
limits further probes, not the duration of network I/O or provisioning.

Workspace migration must confirm the source is paused before exporting the
authoritative snapshot. A warm request still uses filesystem state, not
process RAM. Live migration remains disabled even if CRIU is installed until a
real checkpoint/restore backend is validated. Once routing cutover has been
attempted, an ambiguous result requires operator recovery rather than target
termination. The helper alone does not establish a distributed migration
transaction or a VM-grade security boundary.


## Optional stronger CPU-only sandbox

An operator with a Linux Docker daemon and an independently installed and
verified gVisor runtime registered as `runsc` can start a dedicated worker
with `--sandbox-class gvisor`. Provision explicitly requests `--runtime runsc`
and checks the runtime recorded by Docker after creation. Failure is
indeterminate and requires operator recovery; it never retries with runc.
This is not installation or attestation of gVisor. GPU and Podman workers
cannot select this class. No network or other isolation policy is relaxed.

The worker reports its sandbox class in capacity. Set `sandbox_class: gvisor`
on the operator's auto-provision request to exclude plain or legacy workers;
the selected class is carried to provision and cannot override worker policy.
The existing default remains container isolation. Physical gVisor and
kernel-compatibility validation is required on the target host.


Kata Containers may likewise be selected using `--sandbox-class kata` with
a trusted operator-managed Docker runtime registered as `kata`. Requests
explicitly select that runtime and inspect its recorded name. Auto-provision
requires `sandbox_class: kata` to select only matching workers. Neither
Kata installation, hardware virtualization availability, the selected
hypervisor, nor VM-grade attestation is inferred from a runtime name.
No live snapshots are advertised by this adapter.


## Incremental snapshot integrity

The internal v2 snapshot helpers validate the complete workspace-scoped
manifest, file/chunk sizes and hashes in a private staging directory before
replacing the destination. A failed validation leaves existing data intact.
They require exclusive operator access to a quiescent workspace and CAS.
An interrupted directory swap can leave a sibling restore-backup directory;
do not retry until the operator reconciles it. This does not change the
current HTTP v1 snapshot endpoints or enable cross-tenant worker reuse.
CDC scan state is maintained across input reads; invalid CAS reference
ledgers stop GC instead of treating all blobs as unreferenced.
