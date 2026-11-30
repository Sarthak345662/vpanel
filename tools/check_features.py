"""Feature checks for the node-add flow, VPS creation and the Discord command pack."""
import io
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

tmp = tempfile.mkdtemp(prefix="omega-check-")
os.environ["OMEGA_DATA_DIR"] = tmp
os.environ["OMEGA_DB"] = os.path.join(tmp, "omega.db")
os.environ["OMEGA_SECRET_FILE"] = os.path.join(tmp, "secret")
os.environ["OMEGA_NODE_TOKEN_FILE"] = os.path.join(tmp, "node-token")
os.environ["OMEGA_BOT_PREFIX_COMMANDS"] = "0"

import app as panel  # noqa: E402

failures = []

# Keep the real executor: a later section stubs panel.lxc_attach globally.
REAL_LXC_ATTACH = panel.lxc_attach


def check(name, condition, detail=""):
    if condition:
        print(f"PASS  {name}")
    else:
        failures.append(f"{name} {detail}")
        print(f"FAIL  {name} {detail}")


panel.init_db()
conn = panel.get_db()
conn.execute("DELETE FROM nodes WHERE is_local=0")
conn.execute("DELETE FROM vps")
conn.commit()
conn.close()
panel.migrate_nodes()

# 1. Local node is seeded so VPS creation cannot fail with "No online node".
conn = panel.get_db()
nodes = conn.execute("SELECT id, name, status, is_local FROM nodes").fetchall()
conn.close()
check("local node seeded", len(nodes) >= 1 and nodes[0]["is_local"] == 1, str([dict(n) for n in nodes]))
check("local node online", bool(nodes) and nodes[0]["status"] == "online", str(nodes[0]["status"] if nodes else "none"))

conn = panel.get_db()
if not conn.execute("SELECT 1 FROM users WHERE is_admin=1").fetchone():
    conn.execute(
        "INSERT INTO users(username,email,password,is_admin,api_key) VALUES(?,?,?,?,?)",
        ("admin", "admin@vps.local", panel.hash_password("admin"), 1, panel.generate_api_key()),
    )
    conn.commit()
admin_id = conn.execute("SELECT id FROM users WHERE is_admin=1 LIMIT 1").fetchone()["id"]
conn.close()

client = panel.app.test_client()
with client.session_transaction() as sess:
    sess["user_id"] = admin_id
    sess["username"] = "admin"
    sess["is_admin"] = True

for path in ["/dashboard", "/nodes", "/admin/integrations", f"/nodes/connect/{nodes[0]['id']}"]:
    resp = client.get(path)
    check(f"GET {path}", resp.status_code == 200, f"status={resp.status_code}")

# 2. Command preview for the Add Node dialog (per type).
for node_type in ("lxc", "kvm", "incus"):
    resp = client.post("/nodes/command", json={"name": f"node-{node_type}", "ip": "203.0.113.9",
                                               "node_type": node_type})
    data = resp.get_json() or {}
    command = data.get("command", "")
    check(f"command preview {node_type}", resp.status_code == 200 and "--node-connect" in command
          and f"--type {node_type}" in command, command or str(data))

# 3. Add node with only name + IP (no agent running yet).
resp = client.post("/nodes/add", data={"name": "ip-node", "hostname": "198.51.100.7",
                                       "node_type": "kvm", "node_port": "5001"},
                   follow_redirects=True)
body = resp.get_data(as_text=True)
print("   add node ->", resp.status_code, "connect command on page:",
      "--node-connect" in body)
check("POST /nodes/add lands on the connect page", resp.status_code == 200
      and "--node-connect" in body and "ip-node" in body, str(resp.status_code))
conn = panel.get_db()
new_node = conn.execute("SELECT * FROM nodes WHERE name='ip-node'").fetchone()
conn.close()
check("node stored", new_node is not None, "")
if new_node is not None:
    check("node url from ip", new_node["node_url"] == "http://198.51.100.7:5001", new_node["node_url"])
    check("node type stored", str(new_node["node_type"]) == "kvm", str(new_node["node_type"]))
    check("node pending until agent runs", str(new_node["status"]) == "pending", str(new_node["status"]))
    page = client.get(f"/nodes/connect/{new_node['id']}")
    check("connect page renders command", page.status_code == 200
          and "--node-connect" in page.get_data(as_text=True), str(page.status_code))
    status = client.get(f"/nodes/status/{new_node['id']}")
    check("status endpoint", status.status_code == 200 and status.get_json()["online"] is False,
          str(status.get_json()))

# 3b. Admin pages touched by this change.
integrations = client.get("/admin/integrations")
integrations_body = integrations.get_data(as_text=True)
check("integrations page", integrations.status_code == 200, str(integrations.status_code))
check("bot owner id field present", 'name="bot_owner_id"' in integrations_body)

print("SECTION 4", flush=True)
# 4. VPS creation end to end with the local node (Incus mocked).
import core.vps_types as _vps_types_module  # noqa: E402

_vps_types_module.capabilities = lambda: {"incus": True, "kvm": False, "nonkvm": False,
                                          "types": {"lxc": True, "kvm": False, "nonkvm": False}}
panel.lxc_create = lambda name, *a, **k: name
panel.lxc_attach = lambda *a, **k: (0, "")
resp = client.post("/admin/create-vps", data={
    "user_id": str(admin_id), "os_type": "ubuntu-22.04", "ram": "2048", "cpu": "1",
    "disk": "20", "node_id": str(nodes[0]["id"]), "vps_type": "lxc",
}, follow_redirects=True)
body = resp.get_data(as_text=True)
check("VPS create succeeds", resp.status_code == 200 and "No online node" not in body, str(resp.status_code))
conn = panel.get_db()
vps_rows = conn.execute("SELECT id, container_name, status FROM vps").fetchall()
conn.close()
check("VPS row written", len(vps_rows) >= 1, str([dict(r) for r in vps_rows]))

print("SECTION 5", flush=True)
# 5. Bot command pack registers everything the user asked for.
import discord  # noqa: E402
from discord import app_commands  # noqa: E402
from core.bot_commands import register_bot_commands  # noqa: E402

bot_client = discord.Client(intents=discord.Intents.none())
tree = app_commands.CommandTree(bot_client)
helpers = {
    "get_db": panel.get_db,
    "get_settings": panel.get_settings,
    "add_log": panel.add_log,
    "get_node_for_vps": panel.get_node_for_vps,
    "load_bot_admins": panel.load_bot_admins,
    "save_bot_admins": panel.save_bot_admins,
    "prefix_enabled": lambda: False,
    "logger": panel.app.logger,
}
registered = register_bot_commands(client=bot_client, tree=tree, discord=discord,
                                   app_commands=app_commands, helpers=helpers)
names = {command.name for command in tree.get_commands()}
ports = next((c for c in tree.get_commands() if c.name == "ports"), None)
sub = {c.name for c in ports.commands} if ports else set()
required = [
    "ping", "uptime", "plans", "freeplans", "stats", "claimfree", "myvps", "list",
    "manage", "share-user", "share-ruser", "manage-shared", "mangage",
    "vpsinfo", "vps-stats", "restart-vps", "renew-vps", "clone-vps", "snapshot",
    "restore-backup", "addinv", "removeinv", "addboost", "removeboost", "user-stats",
    "invite-logs", "boost-logs", "create", "delete-vps", "add-resources", "resize-vps",
    "suspend-vps", "unsuspend-vps", "suspension-logs", "whitelist-vps", "userinfo",
    "list-all", "serverstats", "stop-vps-all", "migrate-vps", "vps-network",
    "apply-permissions", "fix-internet", "lxc-list", "admin-add", "admin-remove",
    "admin-list", "purge-prot", "purge-remove-prot", "purge-list-protected",
    "purge-vm-all", "confirm-purge-all", "purge-data", "confirm-purge", "exec",
    "ports-add-user", "ports-remove-user", "ports-revoke", "set-status", "change-mode",
    "maintenance", "thresholds", "set-threshold", "check-resources", "machine-status",
    "help", "commands", "ports",
]
missing = [name for name in required if name not in names]
check("all slash commands registered", not missing, f"missing={missing} sub={sub}")
check("ports group subcommands", sub == {"add", "list", "remove"}, str(sub))
print(f"\nregistered {len(names)} top-level commands + {len(sub)} port subcommands")

print("SECTION 6", flush=True)
# 6. Handlers actually execute (no Discord context needed).
import asyncio  # noqa: E402

actor = {"discord_id": "42", "username": "tester", "user": None, "admin": True}
for command_name in ("ping", "plans", "freeplans", "thresholds", "help", "user-stats"):
    text = asyncio.run(registered["run"](command_name, actor, {}))
    check(f"handler {command_name}", isinstance(text, str) and len(text) > 10, str(text)[:120])
help_text = asyncio.run(registered["run"]("help", actor, {}))
check("help lists admin commands", "/purge-vm-all" in help_text and "/ports add" in help_text)

print("SECTION 7", flush=True)
# 7. The SSHX step must not kill the shell that runs it, and a KVM guest whose
#    Incus agent is still starting must be retried instead of reported broken.
import subprocess as _sp  # noqa: E402
import time as _time  # noqa: E402

captured = {}


def _fake_attach(name, command, timeout=60, **kwargs):
    captured["command"] = command
    return 0, b"https://sshx.io/s/checkshare"


conn = panel.get_db()
conn.execute(
    "INSERT INTO vps (user_id, node_id, container_id, container_name, ssh_command, "
    "os_type, ram, cpu, disk, status) VALUES (?,?,?,?,?,?,?,?,?,?)",
    (admin_id, nodes[0]["id"], "omega-check-lxc", "omega-check-lxc", "",
     "ubuntu-22.04", "2GB", "1 vCPU", "20GB", "running"),
)
conn.commit()
sshx_vps_id = conn.execute("SELECT id FROM vps WHERE container_id='omega-check-lxc'").fetchone()["id"]
conn.close()

real_attach = REAL_LXC_ATTACH
real_status = panel.lxc_status
real_start = panel.lxc_start
panel.lxc_attach = _fake_attach
panel.lxc_status = lambda name: "running"
panel.lxc_start = lambda name: True
try:
    url = panel._omega_bot_ensure_sshx(sshx_vps_id, force=True)
finally:
    panel.lxc_attach = real_attach
    panel.lxc_status = real_status
    panel.lxc_start = real_start

script = captured.get("command", "")
check("sshx link returned", url == "https://sshx.io/s/checkshare", url)
check("sshx step does not pkill -f itself", "pkill -f" not in script, script[:160])
check("sshx step tracks a pid file", "/tmp/sshx.pid" in script, script[:160])
if _sp is not None and script:
    parsed = _sp.run(["/bin/sh", "-n"], input=script, text=True, capture_output=True)
    check("sshx step is valid shell", parsed.returncode == 0, parsed.stderr[:200])

check("agent error detected",
      panel._omega_agent_not_ready(b"Error: VM agent isn't currently running"), "")
check("real output not mistaken for agent error",
      not panel._omega_agent_not_ready(b"OMEGA_PASSWORD_OK"), "")

agent_calls = []


def _fake_cli(name, command, timeout):
    agent_calls.append(command)
    if len(agent_calls) == 1:
        return 1, b"Error: VM agent isn't currently running"
    return 0, b"agent-ready"


real_kind = panel.omega_vps_kind
real_base = panel._omega_lxc_attach_base
real_cli = panel._omega_instance_exec_cli
real_sleep = _time.sleep
panel.omega_vps_kind = lambda name, default="lxc": "kvm"
panel._omega_lxc_attach_base = lambda *a, **k: (1, b"")
panel._omega_instance_exec_cli = _fake_cli
_time.sleep = lambda seconds: None
try:
    code, output = panel.lxc_attach("omega-check-kvm", "true", timeout=45)
finally:
    panel.omega_vps_kind = real_kind
    panel._omega_lxc_attach_base = real_base
    panel._omega_instance_exec_cli = real_cli
    _time.sleep = real_sleep
check("kvm agent wait retries the command", code == 0 and output == b"agent-ready",
      f"code={code} out={output!r} calls={len(agent_calls)}")

check("sshx step falls back to wget", "wget" in script, script[:160])

print("SECTION 8", flush=True)
# 8. Create must keep moving after the instance exists: the SSHX link is best
#    effort, and refreshing it must not wipe the root password.
conn = panel.get_db()
conn.execute(
    "INSERT INTO vps (user_id, node_id, container_id, container_name, ssh_command, ssh_password, "
    "os_type, ram, cpu, disk, status) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
    (admin_id, nodes[0]["id"], "omega-check-sshx2", "omega-check-sshx2", "",
     "keepme", "ubuntu-22.04", "2GB", "1 vCPU", "20GB", "running"),
)
conn.commit()
keep_id = conn.execute("SELECT id FROM vps WHERE container_id='omega-check-sshx2'").fetchone()["id"]
conn.close()

real_attach = panel.lxc_attach
real_status = panel.lxc_status
real_start = panel.lxc_start
panel.lxc_attach = _fake_attach
panel.lxc_status = lambda name: "running"
panel.lxc_start = lambda name: True
try:
    panel._omega_bot_ensure_sshx(keep_id, force=True, timeout=30, wait_ssh=0)
finally:
    panel.lxc_attach = real_attach
    panel.lxc_status = real_status
    panel.lxc_start = real_start
conn = panel.get_db()
row = conn.execute("SELECT ssh_password FROM vps WHERE id=?", (keep_id,)).fetchone()
conn.close()
check("sshx refresh keeps the root password",
      bool(row) and row["ssh_password"] == "keepme",
      str(row["ssh_password"] if row else None))

real_ensure = panel._omega_bot_ensure_sshx


def _boom(*a, **k):
    raise RuntimeError("guest is not ready")


panel._omega_bot_ensure_sshx = _boom
try:
    failed_link = panel._omega_create_sshx_for_new_vps(keep_id, "nonkvm")
finally:
    panel._omega_bot_ensure_sshx = real_ensure
check("create survives a failed sshx step", failed_link == "", repr(failed_link))

conn = panel.get_db()
conn.execute("DELETE FROM vps WHERE id=?", (keep_id,))
conn.execute("DELETE FROM vps WHERE container_id='omega-check-lxc'")
conn.commit()
conn.close()

print("SECTION 9", flush=True)
# 9. Creating or replacing an SSHX link must not block the browser: the panel
#    starts a job, the page polls it, and the finished link lands in the row.
conn = panel.get_db()
conn.execute(
    "INSERT INTO vps (user_id, node_id, container_id, container_name, ssh_command, ssh_password, "
    "os_type, ram, cpu, disk, status, vps_type) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
    (admin_id, nodes[0]["id"], "omega-check-sshx3", "omega-check-sshx3", "",
     "pw", "ubuntu-22.04", "2GB", "1 vCPU", "20GB", "running", "lxc"),
)
conn.commit()
job_vps_id = conn.execute("SELECT id FROM vps WHERE container_id='omega-check-sshx3'").fetchone()["id"]
conn.close()

real_ensure = panel._omega_bot_ensure_sshx
seen = {}


def _fake_ensure(vps_id, force=False, timeout=None, wait_ssh=None, report=None):
    seen["wait_ssh"] = wait_ssh
    if report:
        report(30, "Installing sshx inside the VPS\u2026")
    return "https://sshx.io/s/jobtest"


panel._omega_bot_ensure_sshx = _fake_ensure
job_id = None
status = None
try:
    started = client.post("/vps/%d/sshx-job" % job_vps_id, headers={"Accept": "application/json"})
    started_data = started.get_json() or {}
    job_id = started_data.get("job_id")
    deadline = _time.time() + 10
    while job_id and _time.time() < deadline:
        polled = client.get("/api/vps-create/%d" % job_id).get_json() or {}
        status = polled.get("status")
        if status in ("done", "error"):
            break
        _time.sleep(0.1)
finally:
    panel._omega_bot_ensure_sshx = real_ensure

check("sshx job endpoint returns a job", started.status_code == 200 and bool(job_id),
      str(started_data))
check("sshx job finishes without blocking the request", status == "done", str(status))
conn = panel.get_db()
job_row = conn.execute("SELECT ssh_command FROM vps WHERE id=?", (job_vps_id,)).fetchone()
conn.close()
check("sshx job stores the new link",
      bool(job_row) and job_row["ssh_command"] == "https://sshx.io/s/jobtest",
      str(job_row["ssh_command"] if job_row else None))
page = client.get("/vps/%d" % job_vps_id)
page_body = page.get_data(as_text=True)
check("vps page offers the job-driven sshx button",
      page.status_code == 200 and 'data-sshx-url="/vps/%d/sshx-job"' % job_vps_id in page_body,
      str(page.status_code))
check("vps page shows the new sshx link", "https://sshx.io/s/jobtest" in page_body, "")

conn = panel.get_db()
conn.execute("DELETE FROM vps WHERE id=?", (job_vps_id,))
conn.execute("DELETE FROM vps_create_jobs WHERE vps_id=?", (job_vps_id,))
conn.commit()
conn.close()

print("SECTION 10", flush=True)
# 10. Real failures seen in production: guests with a dead systemd-resolved
#     stub had no DNS, and Non-KVM guests were declared broken before a TCG
#     boot finished.
import inspect as _inspect
ensure_src = _inspect.getsource(panel._omega_bot_ensure_sshx)
check("sshx step repairs guest DNS before downloading",
      "resolved.conf.d" in ensure_src and "nameserver 1.1.1.1" in ensure_src, "")
check("start/create hook repairs guest DNS",
      "resolved.conf.d" in _inspect.getsource(panel._lxc_fix_networking), "")
wait_src = _inspect.getsource(panel._omega_wait_guest_ssh)
check("non-kvm boot wait is patient and reports progress",
      "timeout=420" in wait_src and "report(" in wait_src, "")
check("non-kvm boot wait shows the console tail on failure",
      "Console tail" in wait_src, "")
check("sshx job waits for a non-kvm boot",
      "OMEGA_NONKVM_SSH_WAIT" in _inspect.getsource(panel._omega_start_sshx_job), "")
check("sshx starts under a pty and retries without one",
      "script -qfc" in ensure_src and ensure_src.count("setsid sshx") >= 2, "")
check("sshx failure reports a log size and a foreground try",
      "logbytes:" in ensure_src and "fg: " in ensure_src, "")
bot_src = _inspect.getsource(panel._omega_bot_ensure_sshx)
check("sshx no-url error keeps the guest log tail",
      "| sshx log: " in bot_src and "never printed a share link" in bot_src, "")
check("sshx waits briefly for a late link",
      "late link poll failed" in bot_src, "")
check("create flow keeps sshx progress inside 92-99%",
      "92 + int(" in _inspect.getsource(panel._create_vps_for_user), "")

# Guest networking for real: with only loopback inside, the panel must hand the
# guest a static address from the bridge subnet and every script must be valid.
import subprocess as _subproc


class _FakeProc:
    def __init__(self, rc=1, out=b""):
        self.returncode, self.stdout, self.stderr = rc, out, b""


def _fake_incus(record):
    def run(cmd, **kw):
        record.append(list(cmd))
        text = " ".join(str(c) for c in cmd)
        if "config show" in text:
            return _FakeProc(0, b"devices:\n  eth0:\n    network: incusbr0\n")
        if "ipv4.address" in text:
            return _FakeProc(0, b"10.9.0.1/24\n")
        if "ipv4.gateway" in text:
            return _FakeProc(0, b"10.9.0.1\n")
        return _FakeProc(1, b"")
    return run


_net_calls = []
_real_run, _real_sleep = _subproc.run, panel.time.sleep
_subproc.run = _fake_incus(_net_calls)
panel.time.sleep = lambda *a, **k: None
try:
    panel._lxc_fix_networking("omega-net-check")
finally:
    _subproc.run, panel.time.sleep = _real_run, _real_sleep

_guest_cmds = [c[-1] for c in _net_calls
               if c[:4] == ["incus", "exec", "omega-net-check", "--"]]
check("sshx job repairs the guest network before asking for a link",
      "_lxc_fix_networking(container_id, budget=45)" in ensure_src, "")
check("guest networking repair is time boxed",
      "budget=120" in _inspect.getsource(panel._lxc_fix_networking)
      and "out_of_time()" in _inspect.getsource(panel._lxc_fix_networking), "")
check("non-kvm wait notices a console that stopped growing",
      "boot stalled" in wait_src and "console_size" in wait_src, "")
nonkvm_script = io.open(os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "scripts", "vizion-nonkvm.sh"),
    encoding="utf-8").read()
check("tcg boot uses one vCPU and an entropy device",
      "-device virtio-rng-pci" in nonkvm_script
      and 'smp=1' in nonkvm_script and 'accel" != "kvm' in nonkvm_script, "")
check("guest networking asks the DHCP clients for a lease",
      any("dhclient" in c for c in _guest_cmds), "")
check("guest networking tries a networkd DHCP profile",
      any("10-omega-dhcp.network" in c for c in _guest_cmds), "")
check("guest networking falls back to a static bridge address",
      any("ip addr add 10.9.0." in c for c in _guest_cmds), "")
_parse_ok = True
for _body in _guest_cmds:
    if _real_run(["sh", "-n", "-c", _body],
                 capture_output=True, text=True).returncode:
        _parse_ok = False
check("every guest networking script parses in sh", _parse_ok, "")
check("sshx script brings eth0 up before downloading",
      "ip -4 -o addr show scope global" in ensure_src and "dhclient" in ensure_src, "")
check("sshx network failure shows the interface address",
      "addr: /" in ensure_src, "")

# 13. Node connect: name + IP in, one command out, agent enroll online.
root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
modal = panel.EMBEDDED_TEMPLATES["nodes.html"].split('id="addNodeModal"')[1] \
    .split('id="editNodeModal"')[0]
check("add-node form asks only for a name and the VPS IP",
      'name="name"' in modal and 'name="hostname"' in modal
      and 'name="node_port"' not in modal and 'name="max_vps"' not in modal, "")
check("add-node form leaves the stack to the server",
      "auto" in panel.NODE_INSTALL_TYPES
      and "or 'auto'" in _inspect.getsource(panel.add_node), "")
connect_cmd = panel._omega_node_connect_command(
    {"name": "edge-1", "node_url": "http://203.0.113.9:5001",
     "node_type": "auto", "hostname": "203.0.113.9"},
    panel_url="http://panel.example:5000", key="k" * 10)
check("connect command is one line that installs and connects",
      connect_cmd.count("\n") == 0 and "--node-connect" in connect_cmd
      and "http://panel.example:5000" in connect_cmd
      and "--type auto" in connect_cmd, connect_cmd[:120])
omega = io.open(os.path.join(root, "vizion.sh"), encoding="utf-8").read()
check("vizion.sh forwards --type to the connect step",
      'NODE_CONNECT_ARGS+=("--type"' in omega, "")
check("vizion.sh resolves an auto stack on the node", "resolve_node_type" in omega
      and 'auto|"")' in omega, "")
installer = io.open(os.path.join(root, "scripts", "vizion-node-install.sh"),
                    encoding="utf-8").read()
check("agent key is synced with the panel node token",
      'cp -f /etc/omega-panel/node-token "${INSTALL_DIR}/.node_api_key"' in installer, "")
check("installer auto-detect checks /dev/kvm",
      'if [[ -e /dev/kvm ]]; then' in installer, "")

# The one-line command is flags only; before the dispatch guard it fell through
# to the menu and exited "No interactive terminal" without connecting anything.
import shutil
import subprocess
dispatch = os.path.join(tmp, "dispatch")
shutil.rmtree(dispatch, ignore_errors=True)
os.makedirs(os.path.join(dispatch, "scripts"))
shutil.copy(os.path.join(root, "vizion.sh"), dispatch)
open(os.path.join(dispatch, "setup.sh"), "w").close()
stub_log = os.path.join(dispatch, "out.txt")
for name, body in (("vizion-node-install.sh", "INSTALL_ARGS: $*\n"),
                   ("vizion-node-connect.sh", "CONNECT_ARGS: $*\n")):
    path = os.path.join(dispatch, "scripts", name)
    with open(path, "w") as handle:
        handle.write('#!/usr/bin/env bash\necho "%s" >> %s\nexit 0\n' % (body, stub_log))
    os.chmod(path, 0o755)
ran = subprocess.run(
    ["bash", "vizion.sh", "--node-connect", "--panel", "http://panel.example:5000",
     "--key", "K1", "--name", "n1", "--url", "http://203.0.113.9:5001",
     "--type", "auto"],
    cwd=dispatch, capture_output=True, text=True, timeout=90,
    env=dict(os.environ, OMEGA_NO_ANIM="1"))
stub_text = ""
if os.path.exists(stub_log):
    stub_text = io.open(stub_log, encoding="utf-8").read()
no_systemd = "systemd is required" in (ran.stdout + ran.stderr)
check("one-line connect command runs the connect step, not the menu",
      no_systemd or "CONNECT_ARGS: --panel http://panel.example:5000 --key K1 --name n1"
      in stub_text, (ran.stdout + ran.stderr)[-180:])
check("one-line connect command keeps the panel/name/url arguments",
      no_systemd or "--url http://203.0.113.9:5001" in stub_text, stub_text[-160:])

client = panel.app.test_client()
enroll_key = panel._omega_node_enroll_key()
resp = client.post("/api/nodes/enroll",
                   json={"name": "edge-1", "node_url": "http://203.0.113.9:5001",
                         "token": "a" * 64, "hostname": "203.0.113.9"},
                   headers={"X-Omega-Enroll": enroll_key})
check("connect command enrolls the node", resp.status_code == 200,
      resp.get_data(as_text=True)[:140])
conn = panel.get_db()
row = conn.execute("SELECT * FROM nodes WHERE name='edge-1'").fetchone()
conn.close()
check("enrolled node is online with the agent token as its API key",
      bool(row) and row["status"] == "online" and row["api_key"] == "a" * 64
      and row["node_url"] == "http://203.0.113.9:5001", "")
bad = client.post("/api/nodes/enroll",
                  json={"name": "edge-2", "node_url": "http://203.0.113.10:5001",
                        "token": "b" * 64},
                  headers={"X-Omega-Enroll": "wrong-key"})
check("enrollment rejects a wrong enrollment key", bad.status_code == 403, "")

# 14. Accounts: default admin, login by username/email and admin user creation.
conn = panel.get_db()
admin_row = conn.execute("SELECT * FROM users WHERE is_admin=1 ORDER BY id LIMIT 1").fetchone()
conn.close()
check("default admin is admin / admin / admin@gmail.com",
      bool(admin_row) and admin_row["username"] == "admin"
      and admin_row["email"] == "admin@gmail.com"
      and panel.verify_password(admin_row["password"], "admin"), "")
login_client = panel.app.test_client()
resp = login_client.post("/login", data={"username": "admin@gmail.com", "password": "admin"})
check("login accepts the admin email address",
      resp.headers.get("Location", "").endswith("/admin"), resp.status_code)
resp = login_client.post("/login", data={"username": "ADMIN", "password": "admin"})
check("login ignores the case of a username",
      resp.headers.get("Location", "").endswith("/admin"), resp.status_code)

from werkzeug.security import generate_password_hash
conn = panel.get_db()
conn.execute("DELETE FROM users WHERE username='legacy1'")
conn.execute("INSERT INTO users (username,email,password) VALUES (?,?,?)",
             ("legacy1", "legacy1@example.com", generate_password_hash("legacy1pw")))
conn.commit()
conn.close()
legacy_client = panel.app.test_client()
resp = legacy_client.post("/login", data={"username": "legacy1", "password": "legacy1pw"})
check("an account with an older scrypt password still logs in",
      resp.headers.get("Location", "").endswith("/dashboard"), resp.status_code)

admin_client = panel.app.test_client()
admin_client.post("/login", data={"username": "admin", "password": "admin"})
page = admin_client.get("/admin/users")
check("users page offers a create-user form",
      page.status_code == 200 and 'action="/admin/users/create"' in page.get_data(as_text=True),
      page.status_code)
admin_client.post("/admin/users/create",
                  data={"username": "paneluser", "email": "paneluser@gmail.com",
                        "password": "paneluser1"})
conn = panel.get_db()
created = conn.execute("SELECT * FROM users WHERE username='paneluser'").fetchone()
conn.close()
check("admin create user stores the account",
      bool(created) and created["email"] == "paneluser@gmail.com", "")
new_client = panel.app.test_client()
resp = new_client.post("/login", data={"username": "paneluser@gmail.com", "password": "paneluser1"})
check("the created user can log in with its email",
      resp.headers.get("Location", "").endswith("/dashboard"), resp.status_code)
admin_client.post("/admin/users/create",
                  data={"username": "paneluser", "email": "other@gmail.com",
                        "password": "paneluser1"})
conn = panel.get_db()
count = conn.execute("SELECT COUNT(*) c FROM users WHERE lower(username)='paneluser'").fetchone()["c"]
conn.close()
check("a duplicate username is not created twice", count == 1, count)

reg_client = panel.app.test_client()
reg_client.post("/register", data={"username": "RegUser", "email": "reg@example.com",
                                   "password": "regpass1", "confirm_password": "regpass1"})
conn = panel.get_db()
row = conn.execute("SELECT username FROM users WHERE lower(username)='reguser'").fetchone()
conn.close()
check("registration stores the account", bool(row), "")
resp = reg_client.post("/login", data={"username": "reguser", "password": "regpass1"})
check("a registered user can log in in another case",
      bool(row) and resp.headers.get("Location", "").endswith("/dashboard"), resp.status_code)

# 15. Installer seed step: one connection, and it must never abort an update.
setup_text = io.open(os.path.join(root, "setup.sh"), encoding="utf-8").read()
seed_block = setup_text.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
check("installer seed step reuses one database connection",
      seed_block.index("conn.close()") > seed_block.index("local = conn.execute"), "")
check("installer seed step never aborts an update",
      "except Exception as exc" in seed_block and "sys.exit(0)" in seed_block, "")
seed_proc = subprocess.run(
    [sys.executable, "-"], input=seed_block, capture_output=True, text=True,
    timeout=120, cwd=root,
    env=dict(os.environ, OMEGA_DATA_DIR=os.path.join(tmp, "seed"),
             OMEGA_DB=os.path.join(tmp, "seed", "omega.db")))
check("installer seed step runs without a traceback",
      seed_proc.returncode == 0 and "Traceback" not in seed_proc.stderr,
      (seed_proc.stderr or "")[-160:])

# 16. Incus VM creation on a profile without a root device / storage pool.
import importlib
vt = importlib.import_module("core.vps_types")


class _FakeIncus:
    """Minimal Incus that reproduces the broken default profile."""

    def __init__(self, pool=True, root=True, reject_override=False):
        self.pool = pool
        self.root = root
        self.reject_override = reject_override
        self.inited = 0
        self.launches = []
        self.added_root = 0

    def incus(self, args, timeout=60):
        if list(args[:2]) == ["storage", "list"]:
            return 0, ("pool1,zfs\n" if self.pool else "")
        if list(args[:2]) == ["admin", "init"]:
            self.inited += 1
            self.pool = True
            return 0, "ok"
        if list(args[:3]) == ["profile", "device", "list"]:
            return 0, ("root\n" if self.root else "")
        if list(args[:3]) == ["profile", "device", "get"]:
            return 0, ("disk" if list(args[4:5]) == ["type"] else "/")
        if list(args[:3]) == ["profile", "device", "add"]:
            self.added_root += 1
            self.root = True
            return 0, "Device root added to default"
        if args and args[0] == "image":
            return 0, "ok"
        return 0, ""

    def run(self, cmd, timeout=90):
        if list(cmd[:2]) == ["incus", "launch"]:
            self.launches.append(list(cmd))
            if self.reject_override and any("size=" in part for part in cmd):
                if not any("no-size" in part for part in cmd):
                    self.reject_override = False
                    return 1, ('Error: Cannot override config for device "root": '
                               'Device not found in profile devices')
            return 0, "Launched"
        return 0, ""


def _create_with(fake):
    real_incus, real_run, real_cli = vt._incus, vt._run, vt.cli
    real_supported = getattr(vt, "require_supported", None)
    vt._incus, vt._run, vt.cli = fake.incus, fake.run, (lambda: "incus")
    # This runner has no /dev/kvm; the check is about the Incus profile layout.
    vt.require_supported = lambda vps_type: None
    try:
        vt._IMAGE_ALIAS_CACHE.clear()
        return vt.create_instance("vps-test", "ubuntu/22.04", "kvm", False, 2, 2048, 20)
    finally:
        vt._incus, vt._run, vt.cli = real_incus, real_run, real_cli
        if real_supported is not None:
            vt.require_supported = real_supported


fake = _FakeIncus(pool=False, root=False)
try:
    _create_with(fake)
    created = True
except Exception as exc:  # noqa: BLE001 - the check reports the real error
    created = False
    create_error = str(exc)
check("kvm create initialises incus when no storage pool exists", fake.inited >= 1, "")
check("kvm create adds the missing root device to the default profile",
      fake.added_root >= 1, getattr(fake, "create_error", ""))
check("kvm create launches with the root size after repairing the profile",
      bool(fake.launches) and any("-d" in launch and "root,size=20GiB" in " ".join(launch)
                                  for launch in fake.launches),
      (fake.launches[-1] if fake.launches else []))

fake2 = _FakeIncus(pool=True, root=True, reject_override=True)
try:
    _create_with(fake2)
    retried = True
except Exception:  # noqa: BLE001
    retried = False
check("kvm create retries without the size override when incus rejects it",
      retried and len(fake2.launches) >= 2
      and "-d" not in fake2.launches[-1], [len(fake2.launches)])

# 17. Create dialog offers only the types this node can run, and a failed job
#     must never look finished (it used to jump to 100% right before the error).
# Remote nodes keep the KVM option (their hardware is unknown from here), so
# this check runs on a local-only panel like the one that hit the error.
_conn = panel.get_db()
_conn.execute("DELETE FROM nodes WHERE is_local=0")
_conn.commit()
_conn.close()
dialog_client = panel.app.test_client()
with dialog_client.session_transaction() as sess:
    sess["user_id"] = admin_id
    sess["username"] = "admin"
    sess["is_admin"] = True
page = dialog_client.get("/admin")
admin_html = page.get_data(as_text=True)
kvm_here = panel._omega_kvm_available()
check("GET /admin renders the New VPS dialog",
      page.status_code == 200 and 'name="vps_type"' in admin_html,
      f"status={page.status_code}")
_kvm_at = admin_html.find('value="kvm"')
check("New VPS dialog disables KVM when the node cannot virtualise",
      (("unavailable on this node" in admin_html) == (not kvm_here))
      and (("disabled" in admin_html[_kvm_at:_kvm_at + 60]) == (not kvm_here)),
      f"kvm_available={kvm_here} tag={admin_html[_kvm_at:_kvm_at + 60]!r}")
check("New VPS dialog names the LXC / Non-KVM fallback",
      "Non-KVM, which runs on QEMU software emulation" in admin_html, "")
check("failed create errors offer the type selector instead of a blind retry",
      "TYPE_BLOCKED" in admin_html and "Choose another type" in admin_html, "")

panel.omega_create_jobs_schema()
conn = panel.get_db()
job_id = conn.execute(
    "INSERT INTO vps_create_jobs(user_id, vps_type, status, progress, message)"
    " VALUES(?,?,?,?,?)", (admin_id, "kvm", "queued", 0, "")).lastrowid
conn.commit()
conn.close()

real_create = panel._create_vps_for_user


def _boom_create(user_row, payload):
    raise RuntimeError("/dev/kvm is not available on this node, so KVM virtual machines "
                       "cannot start here. Use the LXC type, the Non-KVM (QEMU TCG) type.")


panel._create_vps_for_user = _boom_create
try:
    panel._omega_run_create_job(job_id, {"id": admin_id}, {"vps_type": "kvm"}, "http://localhost")
    deadline = time.time() + 20
    job_row = None
    while time.time() < deadline:
        conn = panel.get_db()
        job_row = conn.execute("SELECT * FROM vps_create_jobs WHERE id=?", (job_id,)).fetchone()
        conn.close()
        if job_row and job_row["status"] in ("error", "done"):
            break
        time.sleep(0.2)
finally:
    panel._create_vps_for_user = real_create

check("a failed create job ends as an error", bool(job_row) and job_row["status"] == "error",
      job_row["status"] if job_row else "no row")
check("a failed create job keeps its real progress instead of 100%",
      bool(job_row) and int(job_row["progress"] or 0) < 100,
      job_row["progress"] if job_row else "no row")

print("SECTION 18", flush=True)

# Direct SSH (Termius) access: host, port and root password must survive the
# create flow and the SSHX link refresh, for local and remote nodes alike.
conn = panel.get_db()
vps_columns = {row[1] for row in conn.execute("PRAGMA table_info(vps)").fetchall()}
conn.close()
check("vps table stores the direct SSH endpoint",
      {"ssh_host", "ssh_port", "ssh_password"} <= vps_columns, str(sorted(vps_columns)))

real_kind = panel.omega_vps_kind
real_status = panel.lxc_status
real_set_pw = panel.lxc_set_root_password
real_ssh_access = panel._ensure_lxc_ssh_access
real_call_node = panel.call_node_api
real_get_node = panel.get_node_for_vps
real_firewall = panel._open_ssh_firewall_port
real_node_host = panel._node_ssh_host
real_enable_ssh = panel.lxc_enable_ssh
real_verify_pw = panel._ssh_password_works

conn = panel.get_db()
ssh_vps_id = conn.execute(
    "INSERT INTO vps(user_id,node_id,container_id,container_name,status,ssh_password,"
    "os_type,ram,cpu,disk,vps_type) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
    (admin_id, nodes[0]["id"], "omega-check-lxc", "omega-check-lxc", "running",
     "old-secret", "ubuntu-22.04", "1GB", "1 vCPU", "10GB", "lxc")).lastrowid
conn.commit()
conn.close()

panel.omega_vps_kind = lambda cid: "lxc"
panel.lxc_status = lambda cid: "running"
panel.lxc_set_root_password = lambda cid, pw, timeout=120: (True, "")
panel._ensure_lxc_ssh_access = lambda cid: ("panel.example.com", 22011)
panel._open_ssh_firewall_port = lambda port, protocol="tcp": None
panel._node_ssh_host = lambda node: "203.0.113.10"
panel.lxc_enable_ssh = lambda cid, timeout=120: True
panel._ssh_password_works = lambda port, pw, timeout=45: (True, "")
try:
    access = panel._provision_ssh_access(ssh_vps_id)
finally:
    panel.omega_vps_kind = real_kind
    panel.lxc_status = real_status
    panel.lxc_set_root_password = real_set_pw
    panel._ensure_lxc_ssh_access = real_ssh_access
    panel._open_ssh_firewall_port = real_firewall
    panel._node_ssh_host = real_node_host
    panel.lxc_enable_ssh = real_enable_ssh
    panel._ssh_password_works = real_verify_pw

conn = panel.get_db()
row = conn.execute("SELECT ssh_host, ssh_port, ssh_password FROM vps WHERE id=?",
                   (ssh_vps_id,)).fetchone()
conn.close()
check("local LXC gets Termius-ready host/port/password stored",
      row["ssh_host"] == "203.0.113.10" and str(row["ssh_port"]) == "22011"
      and bool(row["ssh_password"]), str(dict(row)))
check("provisioning returns a copyable ssh command",
      access.get("command") == "ssh root@203.0.113.10 -p 22011", repr(access.get("command")))

# A refresh without a password must not blank the stored one.
panel._store_vps_ssh(ssh_vps_id, "203.0.113.10", 22011, "")
conn = panel.get_db()
kept = conn.execute("SELECT ssh_password FROM vps WHERE id=?", (ssh_vps_id,)).fetchone()["ssh_password"]
conn.close()
check("ssh refresh keeps the existing root password", bool(kept), repr(kept))

# Remote node: the panel asks the node agent for the forwarded port.
class _RemoteNode(dict):
    pass

remote = _RemoteNode(id=999, name="remote", is_local=0, node_url="http://198.51.100.7:5001",
                     api_key="k", status="online")
panel.get_node_for_vps = lambda vid: (panel.get_db().execute(
    "SELECT * FROM vps WHERE id=?", (vid,)).fetchone(), remote)
panel.omega_vps_kind = lambda cid: "lxc"
panel.call_node_api = lambda *a, **k: ({"ssh_port": 22055, "password": "node-secret",
                                       "ssh_host": "198.51.100.7"}, 200)
try:
    remote_access = panel._provision_ssh_access(ssh_vps_id)
finally:
    panel.get_node_for_vps = real_get_node
    panel.omega_vps_kind = real_kind
    panel.call_node_api = real_call_node
check("remote node provisioning uses the node's SSH port",
      remote_access["port"] == 22055 and remote_access["host"] == "198.51.100.7"
      and remote_access["password"] == "node-secret", str(remote_access))

# KVM guests cannot answer SSH requests; the error must say so calmly.
panel.omega_vps_kind = lambda cid: "kvm"
try:
    panel._provision_ssh_access(ssh_vps_id)
    kvm_error = ""
except RuntimeError as exc:
    kvm_error = str(exc)
finally:
    panel.omega_vps_kind = real_kind
check("KVM explains why plain SSH is unavailable",
      "KVM" in kvm_error and "SSHX" in kvm_error, kvm_error)

# A password that the guest refuses must never be saved as ready.
panel.omega_vps_kind = lambda cid: "lxc"
panel.lxc_status = lambda cid: "running"
panel.lxc_enable_ssh = lambda cid, timeout=120: True
panel.lxc_set_root_password = lambda cid, pw, timeout=120: (True, "")
panel._ensure_lxc_ssh_access = lambda cid: ("panel.example.com", 22011)
panel._node_ssh_host = lambda node: "203.0.113.10"
panel._open_ssh_firewall_port = lambda port, protocol="tcp": None
panel._ssh_password_works = lambda port, pw, timeout=45: (False, "Permission denied (password).")
try:
    panel._provision_ssh_access(ssh_vps_id)
    bad_pw_error = ""
except RuntimeError as exc:
    bad_pw_error = str(exc)
finally:
    panel.omega_vps_kind = real_kind
    panel.lxc_status = real_status
    panel.lxc_enable_ssh = real_enable_ssh
    panel.lxc_set_root_password = real_set_pw
    panel._ensure_lxc_ssh_access = real_ssh_access
    panel._node_ssh_host = real_node_host
    panel._open_ssh_firewall_port = real_firewall
    panel._ssh_password_works = real_verify_pw
check("a password SSH refuses is never reported as ready",
      "refuses the root password" in bad_pw_error, bad_pw_error)

# The VPS page shows the IP/port/password block and the setup button.
panel._store_vps_ssh(ssh_vps_id, "203.0.113.10", 22011, "")
panel.lxc_status = lambda cid: "running"
panel._get_snapshots = lambda *a, **k: []
page_client = panel.app.test_client()
with page_client.session_transaction() as page_sess:
    page_sess["user_id"] = admin_id
    page_sess["is_admin"] = True
page = page_client.get("/vps/%d" % ssh_vps_id)
body = page.get_data(as_text=True)
panel.lxc_status = real_status
check("VPS page shows the Termius details", page.status_code == 200
      and "SSH Access (Termius)" in body and "203.0.113.10" in body
      and "22011" in body, "status=%s" % page.status_code)
check("VPS page offers SSH setup/reset", ("/vps/%d/ssh-setup" % ssh_vps_id) in body, "")
check("VPS page sshx fallback posts to the user route",
      'url_for' not in body and "admin_regen_ssh" not in body, "")

app_source = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.py"),
                  encoding="utf-8").read()
node_source = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "node.py"),
                   encoding="utf-8").read()
check("sshx refresh never wipes the stored password",
      app_source.count("COALESCE(NULLIF(?, ''), ssh_password)") >= 2, "")
check("node agent exposes the ssh-access endpoint",
      "/api/container/<container_id>/ssh-access" in node_source
      and "def ensure_lxc_ssh_access" in node_source
      and "def container_ssh_access" in node_source, "")

print("SECTION 19", flush=True)

# A create must fail with a real reason, not with image-download percentage
# spam, and the job must hand both SSH and SSHX details to the dialog.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core"))
import vps_types as _vt  # noqa: E402

progress_heavy = ("Retrieving image: rootfs: 91% (9.29MB/s)\r"
                  "Retrieving image: rootfs: 92% (9.34MB/s)\r"
                  "Error: Failed to download image: Get https://images.linuxcontainers.org: "
                  "connection reset by peer")
summary = _vt.error_summary(progress_heavy)
check("create errors drop image progress lines",
      "91%" not in summary and "connection reset" in summary, summary)
check("a progress-only failure still explains itself",
      _vt.error_summary("Retrieving image: rootfs: 93% (9MB/s)") == "", "")
check("dropped image downloads are retried, not failed",
      _vt.looks_like_download_failure(progress_heavy) is True, "")

app_source = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.py"),
                  encoding="utf-8").read()
node_source = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "node.py"),
                   encoding="utf-8").read()
nonkvm_source = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                  "scripts", "vizion-nonkvm.sh"), encoding="utf-8").read()
check("remote creates wait for slow image downloads", "timeout=2400" in app_source, "")
check("node agent waits for slow Non-KVM boots", "timeout=2400" in node_source, "")
check("lxc creates wait for slow image pulls", "timeout=1800" in app_source, "")
check("the dialog advances while the image downloads", "omega-create-heartbeat" in app_source, "")
check("Non-KVM accepts Debian cloud images too",
      "debian-12-genericcloud-amd64.qcow2" in nonkvm_source, "")
check("base image download retries instead of giving up", "--retry 6" in nonkvm_source, "")

# The success dialog shows the SSH details and the SSHX link together.
check("create dialog renders SSH credentials",
      "ocp-cred-row" in app_source and "addCredRow('Host'" in app_source
      and "addCredRow('Password'" in app_source, "")
check("create dialog opens the SSHX link", "Open SSHX" in app_source, "")
check("create dialog shows an improved loading ring",
      "ocp-orbit" in app_source and "ocp-shimmer" in app_source
      and "ocp-halo-ring" in app_source, "")

# Job result carries the credentials to the UI.
real_create = panel._create_vps_for_user
panel._create_vps_for_user = lambda user_row, payload: {
    "vps_id": ssh_vps_id, "name": "omega-check-lxc", "username": "root",
    "password": "job-secret", "ssh_host": "203.0.113.10", "ssh_port": "22011",
    "sshx_link": "https://sshx.io/s/joblink",
}
panel.omega_create_jobs_schema()
conn = panel.get_db()
job_row_id = conn.execute(
    "INSERT INTO vps_create_jobs(admin_id, user_id, vps_type, status, progress, message)"
    " VALUES(?,?,?,?,?,?)", (admin_id, admin_id, "lxc", "queued", 0, "")).lastrowid
conn.commit()
conn.close()
real_forget = panel._omega_forget_backend
panel._omega_forget_backend = lambda *a, **k: None
try:
    panel._omega_run_create_job(job_row_id, {"id": admin_id}, {"vps_type": "lxc"},
                                "http://localhost")
    deadline = time.time() + 20
    job_done = None
    while time.time() < deadline:
        conn = panel.get_db()
        job_done = conn.execute("SELECT * FROM vps_create_jobs WHERE id=?",
                                (job_row_id,)).fetchone()
        conn.close()
        if job_done and job_done["status"] in ("done", "error"):
            break
        time.sleep(0.2)
finally:
    panel._create_vps_for_user = real_create
    panel._omega_forget_backend = real_forget

import json as _json  # noqa: E402
job_result = {}
try:
    job_result = _json.loads(job_done["result"]) if job_done and job_done["result"] else {}
except Exception:
    job_result = {}
check("finished job keeps the SSH details", job_result.get("ssh_host") == "203.0.113.10"
      and job_result.get("ssh_password") == "job-secret", str(job_result))
check("finished job keeps the SSHX link",
      job_result.get("sshx_link") == "https://sshx.io/s/joblink", str(job_result))

job_client = panel.app.test_client()
with job_client.session_transaction() as job_sess:
    job_sess["user_id"] = admin_id
    job_sess["is_admin"] = True
api = job_client.get("/api/vps-create/%d" % job_row_id)
api_data = api.get_json() or {}
check("job API returns credentials to the dialog",
      api.status_code == 200 and (api_data.get("credentials") or {}).get("ssh_port") == "22011",
      str(api_data)[:200])

# --- Section 20: password SSH on Non-KVM guests, vizion file names ----------
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts):
    with open(os.path.join(REPO_ROOT, *parts), encoding="utf-8") as handle:
        return handle.read()


nonkvm_helper = _read("scripts", "vizion-nonkvm.sh")
nonkvm_seed = nonkvm_helper[nonkvm_helper.index("write_seed()"):nonkvm_helper.index("do_create()")]
check("non-kvm seed disables cloud-init's password-auth opt-out",
      "50-cloud-init.conf" in nonkvm_seed and "60-cloudimg-settings.conf" in nonkvm_seed)
check("non-kvm seed keeps a password-login sshd drop-in",
      "99-vizion-ssh.conf" in nonkvm_seed and "PasswordAuthentication yes" in nonkvm_seed
      and "PermitRootLogin yes" in nonkvm_seed)
check("non-kvm seed enables ssh on boot",
      "systemctl enable --now ssh" in nonkvm_seed)
check("non-kvm helper can repair SSH on an existing VPS",
      "fix-ssh) do_fixssh" in nonkvm_helper and "OMEGA_SSH_REPAIRED=1" in nonkvm_helper)
check("repair bumps the cloud-init instance-id so it runs again",
      'instance-id: iid-${NAME}-$(date +%s)' in nonkvm_helper
      and 'cloud-localds "${STATE_DIR}/seed.iso"' in nonkvm_helper)

vps_types_src = _read("core", "vps_types.py")
check("vps_types exposes a non-KVM SSH repair call",
      "def nonkvm_repair_ssh" in vps_types_src and '"fix-ssh"' in vps_types_src)

app_src = _read("app.py")
check("SSH setup can request a guest-side repair",
      "def _provision_ssh_access(vps_id, repair=False, report=None)" in app_src
      and '_provision_ssh_access(vps_id, repair=True)' in app_src)
check("SSH setup asks the remote node to repair too",
      '"repair": bool(repair)' in app_src)
check("new VPS opens its SSH port in the firewall",
      "_open_ssh_firewall_port(ssh_port)\n            _store_vps_ssh" in app_src)

node_src = _read("node.py")
check("node opens the forwarded port after a non-KVM create",
      "_open_firewall_port(info.get('OMEGA_SSH_PORT', ''))" in node_src)
check("node repairs non-KVM password SSH on demand",
      "nonkvm_action(container_id, 'fix-ssh', timeout=420)" in node_src)

check("installer still works from the renamed vizion.sh",
      "${RAW_BASE}/vizion.sh" in _read("install.sh"))
for old, new in (("omega.sh", "vizion.sh"), ("scripts/omega-nonkvm.sh", "scripts/vizion-nonkvm.sh"),
                 ("scripts/omega-node-install.sh", "scripts/vizion-node-install.sh"),
                 ("static/css/omega.css", "static/css/vizion.css"),
                 ("static/js/omega.js", "static/js/vizion.js")):
    check(f"{new} exists", os.path.isfile(os.path.join(REPO_ROOT, new)))
    stale = []
    for base, dirs, names in os.walk(REPO_ROOT):
        dirs[:] = [d for d in dirs if d not in {".git", "artifacts", "legacy_v3", "__pycache__", ".venv", "node_modules"}]
        for name in names:
            if not name.endswith((".py", ".sh", ".html", ".md", ".service", ".timer", ".css", ".js", ".json")):
                continue
            path = os.path.join(base, name)
            try:
                text = open(path, encoding="utf-8").read()
            except (OSError, UnicodeDecodeError):
                continue
            if old in text and os.path.relpath(path, REPO_ROOT) != "tools/check_features.py":
                stale.append(os.path.relpath(path, REPO_ROOT))
    check(f"nothing still points at {old}", not stale, str(stale[:4]))

# --- Section 21: real KVM probe + Non-KVM fallback on hosts without usable KVM ---
check("vps_types really probes KVM with QEMU",
      "def kvm_status" in vps_types_src and "failed to run feature checks" in vps_types_src
      and '"kvm_usable"' in vps_types_src and "q35,accel=kvm" in vps_types_src)
check("kvm capability uses the probe instead of the device file alone",
      'if vps_type == "kvm" and not kvm_status()["ok"]' in vps_types_src)
check("non-KVM creation lives in one reusable helper",
      "def _create_nonkvm_instance" in vps_types_src
      and 'return _create_nonkvm_instance(name, image_alias, nesting, vcpus, memory_mb,' in vps_types_src)
check("unusable KVM falls back to a Non-KVM guest",
      'fallback_from="kvm"' in vps_types_src
      and 'result["fallback_reason"] = caps.get("kvm_detail", "")' in vps_types_src)
check("a refused KVM launch also falls back",
      "kvm_unsupported_error(output)" in vps_types_src
      and 'result["fallback_reason"] = error_summary(output)[:300]' in vps_types_src)
check("panel records the backend that was really created",
      'if instance_info.get("fallback_from"):' in app_src and "vps_type = remote_type" in app_src)
check("node probes KVM and falls back too",
      "def _local_kvm_status" in node_src and "def _node_create_nonkvm" in node_src
      and "fallback_from, vps_type = 'kvm', 'nonkvm'" in node_src
      and "_kvm_error_text(str(create_error))" in node_src)

# --- Section 22: SSH details use the machine IP, not the panel domain ---------
check("SSH host resolves a hostname to its IP",
      "def _resolve_host_ip" in app_src and "_SSH_HOST_IP_CACHE" in app_src
      and "getaddrinfo(host, None, _socket.AF_INET" in app_src)
check("node SSH host prefers the configured public IPv4",
      'configured = str(settings["public_ipv4"] or "").strip()' in app_src
      and "egress = _egress_ipv4()" in app_src)
check("saved VPS rows are rewritten to IP addresses",
      "Could not rewrite SSH hosts to IP addresses" in app_src
      and "UPDATE vps SET ssh_host=? WHERE id=?" in app_src
      and "if not _new_host or not _is_ssh_ip(_new_host)" in app_src)

# --- Section 23: proxy-proof SSH, async SSH setup, phone layout -------------
check("a proxied address is never offered for SSH",
      panel._is_ssh_ip("172.67.214.60") is False
      and panel._is_ssh_ip("104.16.1.1") is False
      and panel._is_ssh_ip("10.0.0.5") is False
      and panel._is_ssh_ip("127.0.0.1") is False
      and panel._is_ssh_ip("203.0.113.10") is True,
      "%s/%s" % (panel._is_ssh_ip("172.67.214.60"), panel._is_ssh_ip("203.0.113.10")))
check("a proxy IP is never stored as the SSH host",
      panel._resolve_host_ip("172.67.214.60") == ""
      and panel._resolve_host_ip("203.0.113.10") == "203.0.113.10", "")
check("the panel asks the machine for its own public IPv4",
      "def _egress_ipv4" in app_src and "_PROXY_IPV4_NETS" in app_src
      and "https://api.ipify.org" in app_src, "")
check("a remote node reports its own public IPv4",
      "/api/netinfo" in node_src and "def node_public_ipv4" in node_src
      and "_ssh_usable_ipv4" in node_src, "")
check("SSH setup can explain a missing public IPv4",
      "Public IPv4" in app_src and "Termius would try the Cloudflare/proxy IP" in app_src, "")

# The SSH setup runs as a job so the browser never sits on a dead spinner.
real_provision = panel._provision_ssh_access
panel._provision_ssh_access = lambda vid, repair=False, report=None: {
    "host": "203.0.113.10", "port": 22011, "password": "job-pass",
    "command": "ssh root@203.0.113.10 -p 22011"}
ssh_client = panel.app.test_client()
with ssh_client.session_transaction() as ssh_sess:
    ssh_sess["user_id"] = admin_id
    ssh_sess["is_admin"] = True
try:
    started = ssh_client.post("/vps/%d/ssh-job" % ssh_vps_id,
                              headers={"Accept": "application/json"})
    ssh_job = started.get_json() or {}
    deadline = time.time() + 15
    ssh_row = None
    while time.time() < deadline:
        conn = panel.get_db()
        ssh_row = conn.execute("SELECT * FROM vps_create_jobs WHERE id=?",
                               (ssh_job.get("job_id") or 0,)).fetchone()
        conn.close()
        if ssh_row and ssh_row["status"] in ("done", "error"):
            break
        time.sleep(0.2)
    ssh_api = ssh_client.get("/api/vps-create/%d" % (ssh_job.get("job_id") or 0))
    ssh_creds = (ssh_api.get_json() or {}).get("credentials") or {}
finally:
    panel._provision_ssh_access = real_provision
check("SSH setup starts a job instead of blocking the request",
      started.status_code == 200 and bool(ssh_job.get("job_id")), str(ssh_job)[:160])
check("the SSH job finishes with Termius credentials",
      bool(ssh_row) and ssh_row["status"] == "done"
      and ssh_creds.get("ssh_host") == "203.0.113.10"
      and str(ssh_creds.get("ssh_port")) == "22011"
      and ssh_creds.get("ssh_password") == "job-pass", str(ssh_creds)[:200])
check("the SSH page uses the job endpoint",
      "def _omega_start_ssh_job" in app_src
      and "/vps/<int:vps_id>/ssh-job" in app_src
      and 'class="js-ssh-job"' in app_src and "data-ssh-job-url" in app_src, "")
check("the SSH dialog shows a real error, a Close button and a timeout",
      "vizion-overlay-msg" in app_src and "SSH not ready" in app_src
      and "Date.now() - startedAt > 600000" in app_src, "")

# Phones: credentials stack, overlays scroll, the sidebar closes on a tap.
check("phones get a usable panel layout",
      ".cred-grid { grid-template-columns: 1fr !important; }" in app_src
      and ".sidebar { width: min(84vw, 300px); }" in app_src
      and "max-height: 88vh" in app_src, "")
check("the mobile sidebar closes after a tap",
      "closest('.sidebar a')" in app_src and "classList.remove('open')" in app_src, "")

# --- Section 24: working SSH password + Minecraft port forwards -------------
check("container sshd gets a password-auth drop-in",
      "00-vizion-password.conf" in app_src and "00-vizion-password.conf" in node_src
      and "50-cloud-init.conf" in app_src and "systemctl restart ssh" in app_src, "")
check("the password shown is tested with a real ssh login",
      "def _ssh_password_works" in app_src
      and "_ssh_password_works(port, password)" in app_src
      and "SSH refuses the root password" in app_src, "")
check("the node tests the password before answering the panel",
      "def _ssh_password_check" in node_src
      and "_ssh_password_check(port, password)" in node_src
      and "password = env.get('SSH_PASSWORD') or password" in node_src, "")
check("a Non-KVM VPS reports the password it really uses",
      "return (status_password or password), port" in app_src, "")

_ports_tpl = panel.EMBEDDED_TEMPLATES.get("ports.html", "")
check("the ports page offers a Minecraft preset and an external port",
      'value="minecraft"' in _ports_tpl
      and 'name="external_port"' in _ports_tpl
      and 'name="forward_kind"' in _ports_tpl
      and "Wings/Pterodactyl" in _ports_tpl, "")
try:
    panel.app.jinja_env.get_template("ports.html")
    _ports_tpl_ok = True
except Exception as _ports_exc:
    _ports_tpl_ok = str(_ports_exc)[:200]
check("the ports page template compiles", _ports_tpl_ok is True, str(_ports_tpl_ok))


class _EmptyForwardDB:
    def execute(self, *args, **kwargs):
        return []


check("a Minecraft forward keeps port 25565 when it is free",
      panel._pick_forward_port(_EmptyForwardDB(), "", "tcp", 25565, False) == 25565, "")
check("a requested external port is honoured",
      panel._pick_forward_port(_EmptyForwardDB(), "25566", "tcp", 25565, False) == 25566, "")
try:
    panel._pick_forward_port(_EmptyForwardDB(), "not-a-port", "tcp", 0, False)
    _bad_port_rejected = False
except ValueError:
    _bad_port_rejected = True
check("a broken external port is refused", _bad_port_rejected, "")
check("a Minecraft preset forces the TCP path",
      "if preset == 'minecraft':" in app_src
      and "forward_kind = 'tcp'" in app_src
      and "preferred = 25565 if preset == 'minecraft' else 0" in app_src, "")
check("port forwards store their protocol and label",
      "ALTER TABLE port_forwards ADD COLUMN protocol" in app_src
      and "ALTER TABLE port_forwards ADD COLUMN label" in app_src
      and "'ipv4', pid, 'tcp', label" in app_src, "")
check("the join address is IP:port and the port is opened",
      '"%s:%d" % (public_ipv4, external_port)' in app_src
      and "_open_ssh_firewall_port(external_port)" in app_src, "")
check("the node opens the port and reports a dead socat",
      "_open_firewall_port(port, protocol)" in node_src
      and "socat could not listen" in node_src, "")

check("a forward opens through Incus when socat is missing",
      "def _add_lxc_forward_device" in app_src
      and "def _start_local_forward" in app_src
      and "def add_forward_device" in node_src
      and "Neither an Incus proxy device nor socat" in node_src, "")
check("a proxy-device forward is removed with its rule",
      "def _remove_lxc_forward_device" in app_src
      and "_remove_lxc_forward_device(container_id, external_port, protocol)" in app_src
      and "remove_forward_device(container_id, port, protocol)" in node_src, "")
check("the installer adds socat for the fallback path",
      "socat" in setup_text
      and "pkg_install_optional socat" in io.open(
          os.path.join(root, "scripts", "vizion-node-install.sh"),
          encoding="utf-8").read(), "")
check("a Non-KVM VPS forwards the port through its sshd",
      "def start_ssh_tunnel_local" in app_src
      and "guest_password, guest_ssh_port = _omega_nonkvm_credentials" in app_src
      and "def start_ssh_tunnel_local" in node_src
      and "vps_type == 'nonkvm'" in node_src, "")

_real_which = panel.shutil.which
_real_add_device = panel._add_lxc_forward_device
panel._add_lxc_forward_device = lambda *a, **k: False
panel.shutil.which = lambda name: None
try:
    panel._start_local_forward("omega-check-lxc", 25999, "10.0.0.2", 25565)
    _socat_error = ""
except RuntimeError as exc:
    _socat_error = str(exc)
finally:
    panel._add_lxc_forward_device = _real_add_device
    panel.shutil.which = _real_which
check("a missing socat becomes an actionable error",
      "socat" in _socat_error and "apt-get install -y socat" in _socat_error, _socat_error)

print()
if failures:
    print("FAILURES:", len(failures))
    for failure in failures:
        print(" -", failure)
    sys.exit(1)
print("ALL FEATURE CHECKS PASSED")
