"""Pod initialization steps run on container creation.

Each step is a small asset script executed once, right after the pod
starts and before it is handed to a session, so the model never sees a
half-initialized pod. A step is one asset file plus one entry in
`POD_INIT_STEPS`: `create_container()` runs every enabled step through
`run_pod_init_steps()` in order.

Steps fail open. A failing step is logged with its output tail and the
pod is handed over anyway: a degraded pod is more useful than no pod,
and every script is written so partial completion leaves the pod's
previous behavior intact.
"""

import base64
import shlex
import struct
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from bollard import Container

from .config import (
    get_logger,
    load_pod_doh_bootstrap,
    load_pod_doh_bootstrap_alt,
    load_pod_doh_uri,
)
from .paths import asset_path, get_data_home
from .pod_io import pod_copy_to, pod_exec

SUCCESS_MARKER = "pod-init: step OK"

# Pod destination of the user's shared directory, copied at pod init.
POD_SHARED_DIR = "/workspace/shared"

# Shadow snapshot store for the rewind feature: a git repo inside the
# pod whose work tree is driven explicitly via GIT_WORK_TREE. The
# workspace root is
# `/workspace`, the directory every command and tool artifact lives in
# (`execute_command`'s runner cds there first); the container's nominal
# WORKDIR is `/`, which holds the pod machinery that must never be
# reverted (/tool_outputs, /user_messages, /home/user/uploads).
REWIND_SNAP_DIR = "/var/lib/syna/snap.git"
REWIND_SNAP_ROOT = "/workspace"

_init_results: dict[int, dict[str, bool]] = {}
_init_results_lock = threading.Lock()


class PodInitStep:
    """One named initialization script with its configuration inputs.

    `asset` is the file name inside the assets folder; `env` maps to the
    environment variables the script reads, and `enabled` decides whether
    the step runs at all, so a config value can switch a step off without
    removing it.
    """

    def __init__(self, name: str, asset: str, env: dict[str, str], enabled: bool):
        self.name = name
        self.asset = asset
        self.env = env
        self.enabled = enabled


def doh_stamp(doh_uri: str, bootstrap: str) -> str:
    """Encode the dnscrypt-proxy stamp for the configured DoH resolver.

    Layout per go-dnsstamps' DoH stamp: protocol byte (0x02), an 8-byte
    little-endian properties word (DNSSEC, NoLog, NoFilter), a
    length-prefixed bootstrap IP that permanently pins the connection
    away from the poisoned resolver path, an empty hash list (the
    certificate validates through the system CA store, so resolver
    certificate rotations cannot break the pod), the length-prefixed
    provider name with its port, and the query path.
    """
    parsed = urlparse(doh_uri)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("the DoH resolver URI must be an https URL")
    provider = f"{parsed.hostname}:{parsed.port or 443}"
    path = parsed.path or "/dns-query"
    stamp = bytearray()
    stamp.append(0x02)
    stamp += struct.pack("<Q", 0b111)
    if bootstrap:
        stamp.append(len(bootstrap))
        stamp += bootstrap.encode()
    else:
        stamp.append(0)
    stamp.append(0)
    stamp.append(len(provider))
    stamp += provider.encode()
    stamp.append(len(path))
    stamp += path.encode()
    return "sdns://" + base64.urlsafe_b64encode(bytes(stamp)).decode().rstrip("=")


def _doh_step() -> PodInitStep:
    """The DoH step, configured from the pod_doh_* configuration keys.

    The primary stamp pins `pod_doh_bootstrap`; `pod_doh_bootstrap_alt`
    registers a second entry on the same provider for resolver
    failover. Both pins must belong to the provider in `pod_doh_uri`.
    When no bootstrap IP is configured, the primary stamp carries no
    address pin and the script gets a bootstrap_resolvers line so
    dnscrypt-proxy can still resolve the provider hostname without the
    poisoned system resolver.
    """
    doh_uri = load_pod_doh_uri()
    bootstrap = load_pod_doh_bootstrap()
    bootstrap_alt = load_pod_doh_bootstrap_alt()
    env = {}
    if doh_uri:
        env["DOH_STAMP"] = doh_stamp(doh_uri, bootstrap)
        if bootstrap_alt and bootstrap_alt != bootstrap:
            env["DOH_STAMP_ALT"] = doh_stamp(doh_uri, bootstrap_alt)
        if not bootstrap:
            env["DOH_NEEDS_BOOTSTRAP"] = "1"
    return PodInitStep(
        name="doh",
        asset="pod_doh_setup.sh",
        env=env,
        enabled=bool(doh_uri),
    )


def pod_init_steps() -> list[PodInitStep]:
    """Every initialization step, in execution order."""
    return [_doh_step(), _rewind_step()]


def _rewind_step() -> PodInitStep:
    """The rewind step: git plus the shadow snapshot store.

    Always enabled: the step installs git into the pod and prepares the
    store the rewind feature snapshots the workspace with. Its result
    gates the feature (`init_results_for`), so a pod without it simply
    runs without rewind.
    """
    return PodInitStep(
        name="rewind",
        asset="pod_rewind_setup.sh",
        env={"SNAP_DIR": REWIND_SNAP_DIR, "SNAP_ROOT": REWIND_SNAP_ROOT},
        enabled=True,
    )


def step_command(step: PodInitStep) -> list[str]:
    """The exec command that runs one step's script inside the pod.

    The script travels base64-encoded so the container's shell never
    sees the host's quoting.
    """
    script = asset_path(step.asset).read_text(encoding="utf-8")
    script = base64.b64encode(script.encode()).decode()
    env_prefix = " ".join(
        f"{key}={shlex.quote(value)}" for key, value in step.env.items()
    )
    inner = (
        f"echo {script} | base64 -d > /tmp/syna_pod_init_{step.name}.sh"
        f" && {env_prefix} bash /tmp/syna_pod_init_{step.name}.sh"
    )
    return ["bash", "-c", inner]


def run_pod_init_steps(container: Container) -> dict[str, bool]:
    """Run every enabled step on a fresh pod; report which went active.

    A step is active when its output carries the success marker; steps
    that error or finish without the marker are logged with the tail of
    their output and skipped.
    """
    results: dict[str, bool] = {}
    for step in pod_init_steps():
        if not step.enabled:
            results[step.name] = False
            continue
        started = time.monotonic()
        try:
            output = pod_exec(container, step_command(step))
        except Exception as exc:
            get_logger().warning(
                "Pod init step '%s' errored; the pod continues without it (%s).",
                step.name,
                exc,
            )
            results[step.name] = False
            continue
        elapsed = time.monotonic() - started
        if SUCCESS_MARKER not in output:
            tail = " ".join(output.split())[-300:]
            get_logger().warning(
                "Pod init step '%s' did not activate after %.1fs; the pod"
                " continues without it (%s).",
                step.name,
                elapsed,
                tail,
            )
            results[step.name] = False
            continue
        get_logger().info("Pod init step '%s' active in %.1fs.", step.name, elapsed)
        results[step.name] = True
    return results


def record_init_results(container: Container, results: dict[str, bool]) -> None:
    """Remember which init steps went active for this pod.

    `create_container` calls this right after `run_pod_init_steps`, so
    feature availability (rewind's git, DoH) can be probed later without
    re-running anything inside the pod. Keyed by container identity like
    the background registries; `forget_init_results` drops the entry at
    pod destruction.
    """
    with _init_results_lock:
        _init_results[id(container)] = dict(results)


def init_results_for(container: Container) -> dict[str, bool]:
    """The recorded init results of a pod; {} when unknown."""
    with _init_results_lock:
        return dict(_init_results.get(id(container), {}))


def forget_init_results(container: Container) -> None:
    """Drop the recorded init results of a pod (destruction path)."""
    with _init_results_lock:
        _init_results.pop(id(container), None)


def shared_dir_report() -> dict:
    """Describe the user's shared directory, creating it when missing.

    The host directory (`<data home>/shared`, so `~/.syna/shared` on an
    installed package) is created empty when absent, per its contract;
    from then on it is the user's to fill. `entries` lists the top-level
    names in directory order.
    """
    host_dir = get_data_home() / "shared"
    host_dir.mkdir(parents=True, exist_ok=True)
    return {
        "host_path": host_dir,
        "pod_path": POD_SHARED_DIR,
        "entries": shared_dir_entries(),
    }


def shared_dir_entries() -> list[str]:
    """The shared directory's top-level names; [] when absent.

    Unlike `shared_dir_report` this never creates the directory: prompt
    building calls it on every session and must stay side-effect free.
    """
    host_dir = get_data_home() / "shared"
    if not host_dir.is_dir():
        return []
    return sorted(path.name for path in host_dir.iterdir())


def copy_shared_dir(container: Container) -> dict | None:
    """Copy the user's shared directory into a fresh pod; None if empty.

    Runs at pod initialization, so every new chat starts with the user's
    shared files in place. Fails open like the other init steps: an
    entry that cannot be copied is logged and skipped, a dead pod skips
    the whole copy, and the report lists only what actually landed so
    the chat notice never overstates.
    """
    logger = get_logger()
    report = shared_dir_report()
    if not report["entries"]:
        return None
    copied: list[str] = []
    host_dir: Path = report["host_path"]
    try:
        pod_exec(
            container,
            ["bash", "-c", f"mkdir -p {shlex.quote(report['pod_path'])}"],
        )
        for name in report["entries"]:
            try:
                pod_copy_to(container, str(host_dir / name), report["pod_path"])
            except Exception:
                logger.exception("Shared entry '%s' could not be copied", name)
                continue
            copied.append(name)
    except Exception:
        logger.exception("Shared directory copy into the pod failed")
        return None
    if not copied:
        return None
    report["copied"] = copied
    logger.info(
        "Copied %d shared entries from %s into %s",
        len(copied),
        host_dir,
        report["pod_path"],
    )
    return report


def _home_directory() -> Path:
    """Return the user's home directory for display-path shortening."""
    return Path.home()


def _host_display_path(path: Path) -> str:
    """Render a host path under the user's home directory with a ~ prefix."""
    try:
        relative = path.resolve().relative_to(_home_directory().resolve())
    except ValueError:
        return str(path)
    return str(Path("~") / relative)


def shared_copy_notice(report: dict) -> str:
    """The chat info message for one completed shared-directory copy."""
    copied: list[str] = report["copied"]
    host_dir: Path = report["host_path"]
    dirs = sum(1 for name in copied if (host_dir / name).is_dir())
    files = len(copied) - dirs
    if files == 0:
        noun = "dir" if dirs == 1 else "dirs"
    elif dirs == 0:
        noun = "file" if files == 1 else "files"
    else:
        noun = "items"
    return f"Loaded {len(copied)} {noun} from {_host_display_path(host_dir)}."
