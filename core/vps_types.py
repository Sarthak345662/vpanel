"""Instance backends for the three Proxmox-style VPS types.

* ``lxc``    – system container (Incus/LXD), nesting is ``security.nesting``.
* ``kvm``    – hardware accelerated virtual machine (Incus ``--vm``, needs /dev/kvm).
* ``nonkvm`` – software emulated QEMU (TCG) virtual machine for hosts without
  hardware virtualisation. Managed by ``scripts/vizion-nonkvm.sh``.

Everything is name based, so the panel's existing start/stop/destroy helpers keep
working for containers and Incus VMs. Nesting is applied for all three types.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
NONKVM_SCRIPT = BASE_DIR / "scripts" / "vizion-nonkvm.sh"

TYPES: dict[str, dict] = {
    "lxc": {
        "label": "LXC container",
        "accel": "container",
        "description": "Lightweight system container. Fastest, shares the host kernel.",
        "nesting_hint": "Allows Docker/podman (nested containers) inside the VPS.",
    },
    "kvm": {
        "label": "KVM virtual machine",
        "accel": "kvm",
        "description": "Full hardware-accelerated VM (QEMU/KVM). Requires /dev/kvm.",
        "nesting_hint": "Exposes VT-x/AMD-V to the guest so it can run its own VMs.",
    },
    "nonkvm": {
        "label": "Non-KVM VM (QEMU TCG)",
        "accel": "tcg",
        "description": "Software-emulated VM for hosts without KVM. Slower, but a real VM.",
        "nesting_hint": "Emulates VMX/SVM where the QEMU build supports it (best effort).",
    },
}

DEFAULT_TYPE = "lxc"


class VpsTypeError(RuntimeError):
    pass


def normalise_type(vps_type: str | None) -> str:
    value = str(vps_type or "").strip().lower()
    if value in {"vm", "virtual-machine", "virtualmachine", "qemu", "kvm-vm"}:
        return "kvm"
    if value in {"non-kvm", "non_kvm", "tcg", "emulated"}:
        return "nonkvm"
    if value in {"container", "ct", "incus", "lxd"}:
        return "lxc"
    return value if value in TYPES else DEFAULT_TYPE


def type_meta(vps_type: str | None) -> dict:
    return TYPES[normalise_type(vps_type)]


def cli() -> str | None:
    return shutil.which("incus") or shutil.which("lxc")


def _run(cmd: list[str], timeout: int = 120) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout, check=False)
        return proc.returncode, (proc.stdout or "").strip()
    except FileNotFoundError:
        return 127, f"Missing command: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, f"Command timed out after {timeout}s: {' '.join(cmd)}"


_PROGRESS_LINE = re.compile(
    r"^\s*(?:retrieving|copying|downloading|exporting|importing|unpacking|fetching|"
    r"creating|starting|adding)\b", re.I)
_PERCENT_LINE = re.compile(r"^\s*[A-Za-z0-9_\- ./]{1,48}:\s*\d{1,3}(?:\.\d+)?%")
_DOWNLOAD_HINTS = ("retrieving image", "downloading", "download failed", "connection reset",
                   "connection refused", "timed out", "timeout", "no space left", "disk quota",
                   "temporary failure in name resolution", "tls handshake")


def error_summary(output: str, limit: int = 1200) -> str:
    """Last real error lines from an Incus/helper output, without % spam."""
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", str(output or "")) if ln.strip()]
    real = [ln for ln in lines
            if not _PROGRESS_LINE.match(ln) and not _PERCENT_LINE.match(ln)]
    if real:
        return " | ".join(real[-8:])[:limit]
    return ""


def looks_like_download_failure(output: str) -> bool:
    lowered = str(output or "").lower()
    return any(hint in lowered for hint in _DOWNLOAD_HINTS)


def kvm_unsupported_error(output: str) -> bool:
    """True when QEMU/Incus refused to start a VM because KVM is unusable."""
    lowered = str(output or "").lower()
    return any(hint in lowered for hint in _KVM_UNSUPPORTED_HINTS)


_KVM_PROBE_CACHE: dict = {"at": 0.0, "ok": False, "detail": ""}
_KVM_PROBE_TTL = float(os.environ.get("VIZION_KVM_PROBE_TTL", "120"))
_KVM_UNSUPPORTED_HINTS = (
    "failed to run feature checks",
    "is not supported on this server",
    "kvm support is missing",
    "kvm not available",
    "no kvm",
    "failed to initialize kvm",
    "could not initialize kvm",
    "kvm is not supported",
)


def kvm_status(force: bool = False) -> dict:
    """Really try to start a paused QEMU/KVM guest and report what happened.

    ``/dev/kvm`` can exist and still be unusable: a node that is itself a guest
    of another hypervisor without nested virtualisation has the device, but
    QEMU cannot initialise the accelerator. Incus then reports ``QEMU failed to
    run feature checks`` and the create fails, so checking the file alone is not
    enough. The probe asks QEMU to boot a paused VM and quit; a zero exit means
    KVM is really usable. The result is cached briefly because the panel asks
    for capabilities on many pages.
    """
    now = time.time()
    if not force and _KVM_PROBE_CACHE["at"] and now - _KVM_PROBE_CACHE["at"] < _KVM_PROBE_TTL:
        return dict(_KVM_PROBE_CACHE)
    result = {"at": now, "ok": False, "detail": ""}
    if not os.path.exists("/dev/kvm"):
        result["detail"] = "/dev/kvm is missing"
    elif not os.access("/dev/kvm", os.R_OK | os.W_OK):
        result["detail"] = "/dev/kvm is not readable and writable by this service"
    else:
        qemu = shutil.which("qemu-system-x86_64") or shutil.which("qemu-system-x86")
        if not qemu:
            result["detail"] = "qemu-system-x86_64 is not installed"
        else:
            probe = [qemu, "-machine", "q35,accel=kvm", "-display", "none",
                     "-nodefaults", "-m", "64", "-S", "-monitor", "stdio",
                     "-serial", "none", "-no-reboot"]
            try:
                proc = subprocess.run(probe, input="quit\n", stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, timeout=10)
            except subprocess.TimeoutExpired:
                result["detail"] = "QEMU did not answer the KVM test in time"
            except OSError as exc:
                result["detail"] = "could not run qemu: %s" % exc
            else:
                if proc.returncode == 0:
                    result["ok"] = True
                else:
                    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
                    result["detail"] = (lines[-1] if lines else
                                        "QEMU could not start with KVM")[:300]
    _KVM_PROBE_CACHE.update(result)
    return dict(result)


def capabilities() -> dict:
    """What this host can actually create right now."""
    binary = cli()
    kvm_device = os.path.exists("/dev/kvm")
    kvm_probe = kvm_status()
    qemu = shutil.which("qemu-system-x86_64") or shutil.which("qemu-system-x86")
    cloud_localds = shutil.which("cloud-localds")
    qemu_img = shutil.which("qemu-img")
    nonkvm_ok = bool(qemu and qemu_img and cloud_localds)
    incus_version = ""
    if binary:
        rc, out = _run([binary, "--version"], timeout=15)
        if rc == 0:
            incus_version = out.splitlines()[0][:120] if out else ""
    return {
        "incus": bool(binary),
        "incus_binary": binary or "",
        "incus_version": incus_version,
        "kvm_device": kvm_device,
        "kvm_usable": bool(kvm_probe["ok"]),
        "kvm_detail": kvm_probe["detail"],
        "qemu": qemu or "",
        "qemu_img": qemu_img or "",
        "cloud_localds": cloud_localds or "",
        "lxc": bool(binary),
        "kvm": bool(binary and kvm_probe["ok"]),
        "nonkvm": bool(binary and nonkvm_ok),
        "types": {
            "lxc": bool(binary),
            "kvm": bool(binary and kvm_probe["ok"]),
            "nonkvm": bool(binary and nonkvm_ok),
        },
    }


def require_supported(vps_type: str) -> dict:
    vps_type = normalise_type(vps_type)
    caps = capabilities()
    if not caps["incus"]:
        raise VpsTypeError("Incus/LXD is not installed on this node. Run setup.sh first.")
    if vps_type == "kvm" and not caps["kvm"]:
        reason = caps.get("kvm_detail") or "/dev/kvm is not available"
        raise VpsTypeError(
            "This node cannot run KVM virtual machines (" + reason + "). A VPS that runs "
            "inside another VM usually has no nested hardware virtualisation. Use the LXC "
            "or Non-KVM (QEMU TCG) type; the panel also falls back to Non-KVM automatically."
        )
    if vps_type == "nonkvm" and not caps["nonkvm"]:
        missing = [name for name, key in (("qemu-system-x86_64", "qemu"),
                                          ("qemu-img", "qemu_img"),
                                          ("cloud-localds", "cloud_localds")) if not caps[key]]
        raise VpsTypeError(
            "Non-KVM VMs need " + ", ".join(missing) +
            ". Install them on the node (apt-get install qemu-system-x86 qemu-utils cloud-image-utils)."
        )
    return caps


def _run_nonkvm(actions: list[str], timeout: int = 900) -> tuple[int, str]:
    if not NONKVM_SCRIPT.exists():
        return 127, f"Missing helper script: {NONKVM_SCRIPT}"
    return _run(["bash", str(NONKVM_SCRIPT), *actions], timeout=timeout)


def parse_output(output: str) -> dict:
    values: dict[str, str] = {}
    for line in (output or "").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            key, _, value = line.partition("=")
            key = key.strip()
            if key and key.replace("_", "").isalnum():
                values[key] = value.strip()
    return values


def vm_image_ref(alias: str) -> str:
    """Return a VM-capable image reference.

    The panel's OS aliases (for example ``22.04`` or ``debian/13``) resolve to
    locally cached *container* images, and Incus refuses to launch those with
    ``--vm`` ("Asked for a VM but image is of type container"). For VMs we
    therefore always pull from the ``images:`` remote, which ships VM variants.
    """
    value = str(alias or "").strip()
    if not value:
        return "images:ubuntu/22.04"
    if ":" in value:
        return value
    if re.fullmatch(r"\d{2}\.\d{2}", value):
        return f"images:ubuntu/{value}"
    return f"images:{value}"


# ---------------------------------------------------------------------------
# Host capabilities the panel used to hardcode
#
# The old code always launched with ``-d root,size=20GiB`` and implicitly
# expected a storage pool called ``default``. On hosts where Incus was
# initialised with another pool name (or with the ``dir`` driver, which has no
# per-volume size) every container create failed or sat waiting for an image
# that was never pulled. These helpers discover the real host layout so the
# panel works on any Incus install.
# ---------------------------------------------------------------------------
_IMAGE_ALIAS_CACHE: dict[str, tuple[float, str]] = {}


def _incus(args: list[str], timeout: int = 60) -> tuple[int, str]:
    binary = cli()
    if not binary:
        return 127, "Incus/LXD CLI is not installed on this node."
    return _run([binary, *args], timeout=timeout)


def _storage_pools() -> list[tuple[str, str]]:
    code, output = _incus(["storage", "list", "--format", "csv", "-c", "nd"], timeout=20)
    pools: list[tuple[str, str]] = []
    if code == 0:
        for line in output.splitlines():
            parts = [part.strip() for part in line.split(",")]
            if not parts or not parts[0] or parts[0].lower() == "name":
                continue
            driver = parts[1].lower() if len(parts) > 1 else ""
            pools.append((parts[0], driver))
    return pools


def storage_pool() -> tuple[str, str]:
    """Return ``(pool_name, driver)`` for the pool instances are created on."""
    pools = _storage_pools()
    if not pools:
        return "default", ""
    for preferred in ("default", "local", "incus", "pool1", "data"):
        for name, driver in pools:
            if name == preferred:
                return name, driver
    return pools[0]


def pool_supports_size(driver: str) -> bool:
    """``dir``/``cephfs`` pools cannot accept a per-instance disk size."""
    return str(driver or "").lower() not in {"dir", "cephfs", "ceph-object"}


def default_profile_exists() -> bool:
    code, _ = _incus(["profile", "show", "default"], timeout=15)
    return code == 0


def ensure_storage_available() -> tuple[str, str]:
    """Return ``(pool, driver)``, initialising Incus storage when it has none.

    A host where ``incus admin init`` never finished has an empty ``default``
    profile and no storage pool, so every launch fails. Initialise once and
    re-read instead of dropping the request on the user.
    """
    if not _storage_pools():
        for init_args in (["admin", "init", "--auto"], ["admin", "init", "--minimal"]):
            code, _output = _incus(init_args, timeout=420)
            if code == 0:
                break
    if not _storage_pools():
        raise VpsTypeError(
            "Incus has no storage pool, so a VPS cannot be created. Run "
            "'sudo incus admin init --auto' on this node and try again."
        )
    return storage_pool()


def profile_disk_device(profile: str = "default") -> str:
    """Name of the profile's root disk device, or ``""`` when it has none.

    ``incus launch -d root,size=...`` only works when the profile already
    declares that device; a host whose ``incus admin init`` was skipped failed
    every KVM create with ``Cannot override config for device "root": Device
    not found in profile devices``.
    """
    code, output = _incus(["profile", "device", "list", profile, "--format", "csv", "-c", "n"],
                          timeout=20)
    if code != 0:
        return ""
    for raw in output.splitlines():
        name = raw.strip().strip('"')
        if not name:
            continue
        type_code, device_type = _incus(["profile", "device", "get", profile, name, "type"],
                                        timeout=15)
        if type_code != 0 or device_type.strip().strip('"').lower() != "disk":
            continue
        path_code, device_path = _incus(["profile", "device", "get", profile, name, "path"],
                                        timeout=15)
        if path_code == 0 and device_path.strip().strip('"') in ("/", ""):
            return name
    return ""


def _local_image_aliases() -> set[str]:
    code, output = _incus(["image", "list", "--format", "csv", "-c", "l"], timeout=30)
    if code != 0:
        return set()
    return {line.strip() for line in output.splitlines() if line.strip()}


def container_image_ref(alias: str) -> str:
    """Return a reference Incus can launch for a *container*.

    A locally cached alias is preferred (no download); otherwise the image is
    pulled from the upstream ``images:`` remote so a fresh host is not stuck on
    "Image not found".
    """
    value = str(alias or "").strip() or "22.04"
    if ":" in value:
        return value
    cached = _IMAGE_ALIAS_CACHE.get(value)
    if cached and (time.time() - cached[0]) < 300:
        return cached[1]
    aliases = _local_image_aliases()
    if value in aliases:
        _IMAGE_ALIAS_CACHE[value] = (time.time(), value)
        return value
    if "/" not in value and re.fullmatch(r"\d{2}\.\d{2}", value):
        value = f"ubuntu/{value}"
    ref = f"images:{value}"
    _IMAGE_ALIAS_CACHE[value] = (time.time(), ref)
    return ref


def ensure_image(image_ref: str, timeout: int = 1800) -> tuple[bool, str]:
    """Make sure a launchable image exists locally; pull it when missing.

    Returns ``(ok, output)``. Pulling here (instead of inside ``incus launch``)
    lets the panel report real progress to the user and distinguishes a slow
    download from a broken image name.
    """
    binary = cli()
    if not binary:
        return False, "Incus/LXD CLI is not installed on this node."
    ref = str(image_ref or "").strip()
    if not ref:
        return False, "No image reference was given."
    if not ref.startswith("images:") and ":" not in ref:
        # Local alias: nothing to pull, launch resolves it.
        return True, ref
    code, output = _incus(["image", "show", ref], timeout=60)
    if code == 0:
        return True, ref
    for attempt in (1, 2):
        code, output = _incus(["image", "copy", ref, "local:"], timeout=timeout)
        if code == 0:
            return True, output[-400:]
        if attempt == 1 and looks_like_download_failure(output):
            continue
        break
    return False, error_summary(output) or output[-800:]


def nonkvm_repair_ssh(name: str) -> tuple[bool, str]:
    """Re-run cloud-init on an existing Non-KVM VPS so password SSH works.

    Guests created before the sshd drop-in existed answered with
    "Permission denied (publickey)" because the Ubuntu cloud image disables
    password authentication. This rewrites the seed and boots once more.
    """
    code, output = _run_nonkvm(["fix-ssh", "--name", name], timeout=420)
    return code == 0, error_summary(output) or output[-800:]


def status(name: str, vps_type: str = DEFAULT_TYPE) -> dict:
    """Live state of an instance, whatever backend it lives on.

    ``state`` is one of ``running``, ``stopped``, ``not_found`` or ``unknown``
    so callers can render the same badge for LXC, KVM and non-KVM VPSs.
    """
    vps_type = normalise_type(vps_type)
    if vps_type == "nonkvm":
        code, output = _run_nonkvm(["status", "--name", name], timeout=45)
        info = parse_output(output)
        state = str(info.get("OMEGA_STATUS") or "").strip().lower()
        if state in {"running", "stopped", "not_found"}:
            return {"state": state, "ip": info.get("OMEGA_SSH_HOST", "127.0.0.1"),
                    "ssh_port": info.get("OMEGA_SSH_PORT", ""),
                    "password": info.get("OMEGA_SSH_PASSWORD", ""), "raw": output[-600:]}
        lowered = (output or "").lower()
        if "does not exist" in lowered or "not exist" in lowered:
            return {"state": "not_found", "ip": "", "ssh_port": "", "raw": output[-600:]}
        return {"state": "unknown", "ip": "", "ssh_port": "", "raw": output[-600:]}
    code, output = _incus(["info", name], timeout=20)
    if code != 0:
        lowered = (output or "").lower()
        state = "not_found" if ("not found" in lowered or "does not exist" in lowered) else "unknown"
        return {"state": state, "ip": "", "ssh_port": "", "password": "", "raw": output[-600:]}
    running = "status: running" in output.lower()
    return {"state": "running" if running else "stopped", "ip": instance_ip(name, vps_type),
            "ssh_port": "", "password": "", "raw": output[-600:]}


def _create_nonkvm_instance(name: str, image_alias: str, nesting: bool, vcpus: int,
                            memory_mb: int, disk_gb: int, image_path: str = "",
                            fallback_from: str = "") -> dict:
    """Build a software-emulated (QEMU TCG) guest with scripts/vizion-nonkvm.sh."""
    require_supported("nonkvm")
    args = ["create", "--name", name, "--alias", str(image_alias or "ubuntu-22.04"),
            "--cpu", str(int(vcpus)), "--ram-mb", str(int(memory_mb)),
            "--disk-gb", str(int(disk_gb)), "--nesting", ("on" if nesting else "off")]
    if image_path:
        args += ["--base-image", image_path]
    code, output = _run_nonkvm(args, timeout=2400)
    if code != 0:
        detail = error_summary(output) or output[-1200:]
        raise VpsTypeError(f"Non-KVM VM creation failed: {detail}")
    info = parse_output(output)
    result = {"name": name, "vps_type": "nonkvm", "nesting": bool(nesting),
              "ssh_host": info.get("OMEGA_SSH_HOST", "127.0.0.1"),
              "ssh_port": info.get("OMEGA_SSH_PORT", ""),
              "ssh_user": "root",
              "ssh_password": info.get("OMEGA_SSH_PASSWORD", ""),
              "raw": output[-2000:]}
    if fallback_from:
        result["fallback_from"] = fallback_from
    return result


def create_instance(name: str, image_alias: str, vps_type: str = DEFAULT_TYPE,
                    nesting: bool = False, vcpus: int = 2, memory_mb: int = 2048,
                    disk_gb: int = 20, image_path: str = "") -> dict:
    """Create an instance and return {'name', 'vps_type', 'nesting', ...}."""
    vps_type = normalise_type(vps_type)
    if vps_type == "kvm" and not kvm_status()["ok"]:
        # /dev/kvm can exist and still be unusable: a node that is itself a guest
        # without nested virtualisation has the device, but Incus refuses every
        # VM with "QEMU failed to run feature checks". Do not waste the create on
        # a launch that cannot work - build the same server with software
        # emulation instead and let the panel record what was really used.
        caps = capabilities()
        if not caps["incus"]:
            raise VpsTypeError("Incus/LXD is not installed on this node. Run setup.sh first.")
        if caps["nonkvm"]:
            result = _create_nonkvm_instance(name, image_alias, nesting, vcpus,
                                             memory_mb, disk_gb, image_path,
                                             fallback_from="kvm")
            result["fallback_reason"] = caps.get("kvm_detail", "")
            return result
        require_supported("kvm")
    require_supported(vps_type)
    nesting_value = "true" if nesting else "false"

    if vps_type == "nonkvm":
        return _create_nonkvm_instance(name, image_alias, nesting, vcpus, memory_mb,
                                       disk_gb, image_path)

    binary = cli()
    if not binary:
        raise VpsTypeError("Incus/LXD CLI is not installed on this node.")
    if not default_profile_exists():
        raise VpsTypeError(
            "Incus is installed but not initialised (the 'default' profile is missing), "
            "or the panel service account cannot access the Incus socket. Run "
            "'sudo incus admin init --auto' and add the service user to the incus-admin "
            "group, then restart the panel."
        )
    pool_name, pool_driver = ensure_storage_available()
    # The launch override needs a root disk device that the profile really has.
    root_device = profile_disk_device("default")
    if not root_device:
        add_code, add_output = _incus(
            ["profile", "device", "add", "default", "root", "disk", "path=/",
             f"pool={pool_name}"], timeout=60)
        if add_code == 0 or "already exists" in add_output.lower():
            root_device = "root"
    image_ref = vm_image_ref(image_alias) if vps_type == "kvm" else container_image_ref(image_alias)
    ok, image_output = ensure_image(image_ref)
    if not ok:
        raise VpsTypeError(
            f"Could not prepare the image '{image_ref}': {image_output}"
        )
    args = [binary, "launch", image_ref, name]
    if vps_type == "kvm":
        args.append("--vm")
    if pool_name and pool_name != "default":
        args += ["-s", pool_name]
    args += [
        "-c", f"limits.cpu={int(vcpus)}",
        "-c", f"limits.memory={int(memory_mb)}MiB",
        "-c", f"security.nesting={nesting_value}",
    ]
    if vps_type == "lxc":
        # Matches the behaviour of the existing container creation path.
        args += ["-c", "security.privileged=true"]
    if pool_supports_size(pool_driver) and root_device:
        args += ["-d", f"{root_device},size={int(disk_gb)}GiB"]
    code, output = _run(args, timeout=1800)
    if code != 0 and looks_like_download_failure(output):
        # A dropped image download leaves a half-created instance behind; the
        # next launch would fail with "already exists", so remove it first and
        # give the pull one more chance.
        _run([binary, "delete", name, "--force"], timeout=300)
        code, output = _run(args, timeout=1800)
    lowered = output.lower()
    if code != 0 and "-d" in args and (
            "device not found in profile" in lowered
            or "cannot override config" in lowered
            or ("size" in lowered and ("not support" in lowered or "custom" in lowered))):
        # Some storage drivers reject a per-instance root size: retry without it.
        index = args.index("-d")
        args = args[:index] + args[index + 2:]
        code, output = _run(args, timeout=1800)
        lowered = output.lower()
    if code != 0 and image_ref != str(image_alias) and ("not found" in lowered or "no such image" in lowered):
        # The translated remote image does not exist; fall back to the original alias.
        _run([binary, "delete", name, "--force"], timeout=60)
        args[2] = str(image_alias)
        code, output = _run(args, timeout=1800)
    if code != 0 and "exists" in output.lower():
        # A previous switch can leave the old instance (or a half-created one)
        # behind; remove it and retry the launch once.
        _run([binary, "delete", name, "--force"], timeout=300)
        code, output = _run(args, timeout=1800)
    if code != 0:
        # A failed launch can leave a half-created instance behind.
        _run([binary, "delete", name, "--force"], timeout=60)
        if vps_type == "kvm" and kvm_unsupported_error(output):
            # Incus's own feature check can refuse KVM even when the direct QEMU
            # probe passed (older Incus, cgroup or AppArmor limits). Fall back to
            # software emulation rather than failing the whole create.
            if capabilities()["nonkvm"]:
                result = _create_nonkvm_instance(name, image_alias, nesting, vcpus,
                                                 memory_mb, disk_gb, image_path,
                                                 fallback_from="kvm")
                result["fallback_reason"] = error_summary(output)[:300]
                return result
            raise VpsTypeError(
                "This host cannot run KVM virtual machines: /dev/kvm exists but the CPU "
                "does not provide usable hardware virtualisation (common inside another "
                "VM). Create an LXC or Non-KVM (QEMU TCG) VPS instead."
            )
        detail = error_summary(output)
        if not detail:
            detail = ("the node stopped while downloading the image. Check free disk space "
                      "on the node (df -h) and that it can reach images.linuxcontainers.org, "
                      "then try again.")
        raise VpsTypeError(f"Instance creation failed ({vps_type}): {detail}")
    # Some images ignore the launch -c flag; make the nesting state explicit.
    set_nesting(name, vps_type, bool(nesting))
    return {"name": name, "vps_type": vps_type, "nesting": bool(nesting), "raw": output[-2000:]}


def set_nesting(name: str, vps_type: str, enabled: bool) -> tuple[bool, str]:
    vps_type = normalise_type(vps_type)
    value = "true" if enabled else "false"
    if vps_type == "nonkvm":
        code, output = _run_nonkvm(["nesting", "--name", name, "--state", ("on" if enabled else "off")])
        return code == 0, output[-800:]
    binary = cli()
    if not binary:
        return False, "Incus/LXD CLI is not installed on this node."
    code, output = _run([binary, "config", "set", name, "security.nesting", value], timeout=60)
    if code != 0:
        return False, output[-800:] or f"Could not set security.nesting={value}"
    rc, current = _run([binary, "config", "get", name, "security.nesting"], timeout=30)
    if rc == 0 and current:
        return current.strip().lower() == value, current.strip()
    return True, value


def get_nesting(name: str, vps_type: str) -> bool:
    vps_type = normalise_type(vps_type)
    if vps_type == "nonkvm":
        code, output = _run_nonkvm(["nesting", "--name", name, "--show"], timeout=30)
        return code == 0 and "on" in output.lower()
    binary = cli()
    if not binary:
        return False
    code, output = _run([binary, "config", "get", name, "security.nesting"], timeout=30)
    return code == 0 and output.strip().lower() == "true"


def exists(name: str, vps_type: str = DEFAULT_TYPE) -> bool:
    if normalise_type(vps_type) == "nonkvm":
        code, _ = _run_nonkvm(["status", "--name", name], timeout=30)
        return code == 0
    binary = cli()
    if not binary:
        return False
    code, _ = _run([binary, "info", name], timeout=30)
    return code == 0


def action(name: str, vps_type: str, operation: str) -> tuple[bool, str]:
    vps_type = normalise_type(vps_type)
    if operation not in {"start", "stop", "restart"}:
        raise ValueError("Unsupported action")
    if vps_type == "nonkvm":
        if operation == "restart":
            # The QEMU helper only knows start/stop; a restart is both.
            stop_code, stop_out = _run_nonkvm(["stop", "--name", name])
            start_code, start_out = _run_nonkvm(["start", "--name", name])
            return start_code == 0, (start_out or stop_out)[-800:]
        code, output = _run_nonkvm([operation, "--name", name])
        return code == 0, output[-800:]
    binary = cli()
    if not binary:
        return False, "Incus/LXD CLI is not installed on this node."
    args = [binary, operation, name]
    if operation in {"stop", "restart"}:
        args.append("--force")
    code, output = _run(args, timeout=300)
    return code == 0, output[-800:]


def remove(name: str, vps_type: str) -> tuple[bool, str]:
    if normalise_type(vps_type) == "nonkvm":
        code, output = _run_nonkvm(["destroy", "--name", name])
        return code == 0, output[-800:]
    binary = cli()
    if not binary:
        return False, "Incus/LXD CLI is not installed on this node."
    code, output = _run([binary, "delete", name, "--force"], timeout=300)
    lowered = output.lower()
    if code != 0 and ("not found" in lowered or "does not exist" in lowered or "no such" in lowered):
        # Already gone (for example after an earlier failed backend switch).
        return True, "Instance was already removed."
    return code == 0, output[-800:]


def kvm_access_state(name: str, vps_type: str = DEFAULT_TYPE) -> bool:
    """True when /dev/kvm is passed into the instance as a unix-char device."""
    if normalise_type(vps_type) == "nonkvm":
        return False
    binary = cli()
    if not binary:
        return False
    code, output = _run([binary, "config", "device", "list", name], timeout=30)
    return code == 0 and "kvm" in output.lower() and "/dev/kvm" in output


def kvm_access(name: str, vps_type: str, enabled: bool) -> tuple[bool, str]:
    """Attach or detach /dev/kvm inside the instance (KVM access for nested VMs)."""
    vps_type = normalise_type(vps_type)
    if vps_type == "nonkvm":
        return False, "KVM access is not available on the non-KVM backend."
    binary = cli()
    if not binary:
        return False, "Incus/LXD CLI is not installed on this node."
    if enabled:
        code, output = _run([binary, "config", "device", "add", name, "kvm",
                             "unix-char", "path=/dev/kvm"], timeout=60)
        if code != 0 and "already exists" not in output.lower():
            return False, output[-800:] or "Could not attach /dev/kvm"
        return True, "KVM access enabled"
    code, output = _run([binary, "config", "device", "remove", name, "kvm"], timeout=60)
    if code != 0 and ("not found" in output.lower() or "does not exist" in output.lower()):
        return True, "KVM access was already disabled"
    return code == 0, (output[-800:] or "KVM access disabled")


def instance_ip(name: str, vps_type: str) -> str:
    if normalise_type(vps_type) == "nonkvm":
        code, output = _run_nonkvm(["ip", "--name", name], timeout=30)
        value = output.strip().splitlines()[-1].strip() if (code == 0 and output.strip()) else ""
        if value in {"", "0.0.0.0", "::", "[::]"}:
            return "127.0.0.1"
        return value
    binary = cli()
    if not binary:
        return ""
    code, output = _run([binary, "list", name, "--format", "csv", "-c", "4"], timeout=30)
    if code != 0:
        return ""
    for token in (output.replace("(", "").replace(")", "")).split():
        if token.count(".") == 3 and all(part.isdigit() for part in token.split(".")):
            return token
    return ""
