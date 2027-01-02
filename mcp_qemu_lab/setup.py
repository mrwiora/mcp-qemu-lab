"""`qemu-lab setup`: guided host setup built on doctor's checks.

plan() is pure (host facts in, actions out) so it can be tested; Setup.run() shows every command,
asks before running it (sudo only ever after an explicit yes or --yes) and ends with a doctor run.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .doctor import RELOGIN, Check, KvmState, install_argv, subid_argv

# rough per-image build cost on a typical desktop with a fast mirror (first build adds the mkosi tools tree)
IMAGE_COST = {"minimal": (4, 0.6), "kde": (12, 2.2)}  # minutes, GB in the pool
TOOLS_TREE = (3, 2.0)
MATRIX = [("debian", "minimal", False), ("debian", "minimal", True), ("debian", "kde", False),
          ("arch", "minimal", False), ("arch", "minimal", True), ("arch", "kde", False)]
PLUGIN_CMDS = ["/plugin marketplace add mrwiora/mcp-qemu-lab", "/plugin install qemu-lab@mcp-qemu-lab"]


@dataclass
class Options:
    agent: str = "claude"  # claude | pi | both | none
    plugin: bool = False
    images: str = "minimal"  # minimal | all | none
    yes: bool = False
    dry_run: bool = False


@dataclass
class HostFacts:
    fam: str
    user: str
    kvm: KvmState
    checks: dict[str, Check]
    images: list[str]  # names in the pool
    exe: str  # the qemu-lab executable
    integration_current: dict[str, bool] = field(default_factory=dict)  # "claude", "claude-service", "pi"
    pipx: bool = False  # pipx is installed


@dataclass
class Action:
    title: str
    argv: list[str] | None = None  # None: information only
    warning: str | None = None
    info: str | None = None
    optional: bool = False  # nice to have (asked like the others)
    sets_relogin: bool = False
    needs_kvm: bool = False

    @property
    def sudo(self) -> bool:
        return bool(self.argv) and self.argv[0] == "sudo"

    def shell(self) -> str:
        return shlex.join(self.argv) if self.argv else ""


def image_name(distro: str, role: str, luks: bool) -> str:
    return f"{distro}-{role}" + ("-luks" if luks else "")


def _failing(facts: HostFacts, *keys: str) -> list[Check]:
    return [facts.checks[k] for k in keys if k in facts.checks and not facts.checks[k].ok]


def plan(facts: HostFacts, opts: Options) -> tuple[list[Action], list[str]]:
    """→ (actions in order, notes). Nothing here touches the host."""
    actions: list[Action] = []
    notes: list[str] = []
    k = facts.kvm
    # a) KVM access
    if k.state == "no-group":
        actions.append(Action(
            f"give {facts.user} access to /dev/kvm (group {k.group})",
            ["sudo", "usermod", "-aG", k.group, facts.user],
            warning=(f"WARNING: this adds user {facts.user} to group {k.group}, which lets your user start "
                     "hardware-accelerated VMs (direct access to /dev/kvm). It takes effect after you log out "
                     "and back in."),
            sets_relogin=True))
    elif k.state == "pending":
        notes.append(f"{facts.user} is already in group {k.group}, but this login is not: {RELOGIN}.")
    elif k.state == "missing":
        actions.append(Action("KVM is not available", info=(
            "/dev/kvm does not exist, so VMs cannot use hardware virtualization. Enable VT-x (Intel) or "
            "AMD-V/SVM in the BIOS/UEFI setup; inside a VM, enable nested virtualization on the host; check "
            "that the module is loaded: `lsmod | grep kvm` (sudo modprobe kvm_intel or kvm_amd). qemu-lab "
            "cannot fix this automatically.")))
    elif k.state == "denied":
        notes.append("/dev/kvm is not accessible although you are in its group: check its permissions.")
    # a2) PATH for the Claude Code plugin (pipx installs into ~/.local/bin)
    pc = facts.checks.get("path")
    if pc is not None and not pc.ok:
        # the real fix is the recorded path (written by `integration install`, step d); ensurepath is a convenience
        notes.append("qemu-lab is not on a minimal PATH; `qemu-lab integration install …` records its path for the "
                     "Claude Code plugin launcher.")
        if Path(facts.exe).parent == Path.home() / ".local" / "bin" and facts.pipx:
            actions.append(Action("optional: put ~/.local/bin on the PATH of new login shells", ["pipx", "ensurepath"],
                                  optional=True, info="convenience for terminals; the plugin does not need it"))
        if "claude" not in {"claude": ["claude"], "pi": ["pi"], "both": ["claude", "pi"], "none": []}[opts.agent]:
            notes.append("for the Claude Code plugin run `qemu-lab integration install claude --service-only`.")
    # b) packages
    want_images = _images_to_build(facts, opts)
    required = []
    for c in _failing(facts, "qemu", "qemu-devices", "qemu-img", "ovmf", "ovmf-secboot"):
        required += [p for p in c.packages if p not in required]
    if want_images:
        for c in _failing(facts, "mkosi-tools", "git"):
            required += [p for p in c.packages if p not in required]
    if required:
        actions.append(Action(f"install host packages ({', '.join(required)})", install_argv(required, facts.fam)))
    optional = [p for c in _failing(facts, "swtpm", "passt") for p in c.packages]
    if optional:
        actions.append(Action(f"install optional packages ({', '.join(optional)}: TPM emulation, faster NAT)",
                              install_argv(optional, facts.fam), optional=True))
    if want_images and _failing(facts, "subids"):
        actions.append(Action("add subordinate user/group ids (unprivileged image builds)", subid_argv(facts.user)))
    # c) images (mkosi builds need no KVM)
    if want_images:
        mins = sum(IMAGE_COST[r][0] + (1 if lk else 0) for _, r, lk in want_images) + TOOLS_TREE[0]
        gb = sum(IMAGE_COST[r][1] for _, r, _ in want_images) + TOOLS_TREE[1]
        names = ", ".join(image_name(*t) for t in want_images)
        for t in want_images:
            actions.append(Action(f"build image {image_name(*t)}",
                                  [facts.exe, "images", "build", t[0], t[1], *(["--luks"] if t[2] else [])]))
        actions[-len(want_images)].info = (f"{len(want_images)} image(s): {names}. Estimate: ~{mins} min and "
                                           f"~{gb:.1f} GB disk, including the ~2 GB mkosi tools tree of the "
                                           "first build; packages come from the Debian/Arch mirrors.")
    elif opts.images != "none":
        notes.append("images: the requested images are already in the pool.")
    # d) agent integration
    agents = {"claude": ["claude"], "pi": ["pi"], "both": ["claude", "pi"], "none": []}[opts.agent]
    cur = facts.integration_current
    if "claude" in agents:
        if opts.plugin:
            if not cur.get("claude-service"):
                actions.append(Action("install the qemu-lab daemon as a systemd user service",
                                      [facts.exe, "integration", "install", "claude", "--service-only"]))
            actions.append(Action("install the Claude Code plugin", info=(
                "in Claude Code run:\n    " + "\n    ".join(PLUGIN_CMDS) + "\nthen restart the session.")))
        elif not cur.get("claude"):
            actions.append(Action("connect Claude Code (daemon service, MCP server, skill)",
                                  [facts.exe, "integration", "install", "claude"]))
        else:
            notes.append("Claude Code integration is installed and current.")
    if "pi" in agents:
        if not cur.get("pi"):
            actions.append(Action("connect pi (daemon service, ~/.pi/agent/mcp.json, skill)",
                                  [facts.exe, "integration", "install", "pi"]))
        else:
            notes.append("pi integration is installed and current.")
    # e) relogin
    if any(a.sets_relogin for a in actions) or k.state == "pending":
        notes.append("the qemu-lab service started in this login has no KVM access yet: after logging back in, "
                     "run `systemctl --user restart qemu-lab` if `qemu-lab doctor` reports 'daemon KVM access'.")
    elif "service-kvm" in facts.checks and not facts.checks["service-kvm"].ok:
        notes.append(f"the qemu-lab service runs without KVM access: {RELOGIN}, then "
                     "`systemctl --user restart qemu-lab`.")
    return actions, notes


def _images_to_build(facts: HostFacts, opts: Options) -> list[tuple[str, str, bool]]:
    if opts.images == "none":
        return []
    targets = MATRIX if opts.images == "all" else [("debian", "minimal", False)]
    return [t for t in targets if image_name(*t) not in facts.images]


def gather(cfg) -> HostFacts:
    from .doctor import current_user, distro_family, kvm_state, run_checks
    from .integration import Integration, PiIntegration, default_exe
    checks = {c.key: c for c in run_checks(cfg) if c.key}
    pool = Path(cfg.pool_dir)
    images = sorted(p.stem for p in pool.glob("*.json") if "@" not in p.name) if pool.is_dir() else []
    exe = default_exe()
    cur = {}
    try:
        st = Integration(cfg, exe).status()
        svc = st["service"]["up_to_date"] and st["service"]["enabled"] == "enabled"
        cur["claude-service"] = bool(svc)
        cur["claude"] = bool(svc and st["skill"]["up_to_date"] and st["mcp"]["up_to_date"])
        ps = PiIntegration(cfg, exe).status()
        cur["pi"] = bool(svc and ps["skill"]["up_to_date"] and ps["mcp"]["up_to_date"])
    except Exception:  # noqa: BLE001
        pass
    import shutil
    return HostFacts(distro_family(), current_user(), kvm_state(), checks, images, str(exe), cur,
                     pipx=bool(shutil.which("pipx")))


class Refused(Exception):
    pass


@dataclass
class Setup:
    opts: Options
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run
    ask: Callable[[str], str] = input
    out: Callable[[str], None] = print
    isatty: Callable[[], bool] = field(default=lambda: sys.stdin.isatty())
    done: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    def confirm(self, action: Action) -> bool:
        if self.opts.yes:
            return True
        answer = self.ask("  run it? [y/N] ").strip().lower()
        return answer in ("y", "yes")

    def run(self, facts: HostFacts) -> tuple[list[Action], list[str]]:
        if not self.opts.dry_run and not self.opts.yes and not self.isatty():
            raise Refused("qemu-lab setup asks before every command, but stdin is not a terminal. Run it in a "
                          "terminal, pass --yes to run everything without asking, or --dry-run to only see the plan.")
        actions, notes = plan(facts, self.opts)
        self.out(f"qemu-lab setup ({facts.fam} family, user {facts.user})"
                 + ("  [dry run: nothing is executed]" if self.opts.dry_run else ""))
        if not [a for a in actions if a.argv]:
            self.out("nothing to do: the host is set up.")
        for i, a in enumerate(actions, 1):
            self.out(f"\n[{i}/{len(actions)}] {a.title}")
            if a.warning:
                self.out(f"  {a.warning}")
            if a.info:
                self.out("  " + a.info.replace("\n", "\n  "))
            if not a.argv:
                continue
            self.out(f"  $ {a.shell()}")
            if self.opts.dry_run:
                continue
            if not self.confirm(a):
                self.skipped.append(a.title)
                continue
            r = self.runner(a.argv)
            (self.done if r.returncode == 0 else self.failed).append(a.title)
            if r.returncode != 0:
                self.out(f"  failed with exit code {r.returncode}")
        return actions, notes

    def summary(self, actions: list[Action], notes: list[str]) -> None:
        self.out("\nsummary")
        if self.opts.dry_run:
            self.out(f"  planned: {len([a for a in actions if a.argv])} command(s); run without --dry-run to execute")
        for title in self.done:
            self.out(f"  done:    {title}")
        for title in self.skipped:
            self.out(f"  skipped: {title}")
        for title in self.failed:
            self.out(f"  FAILED:  {title}")
        relogin = any(a.sets_relogin and a.title in self.done for a in actions)
        for n in notes:
            self.out(f"  note:    {n}")
        if relogin:
            self.out(f"\n  NEXT: {RELOGIN}, then run `qemu-lab doctor`.\n"
                     "  (`newgrp kvm` gives one shell the group now, not the qemu-lab service.)")


def main(cfg, opts: Options) -> int:
    from .doctor import report
    facts = gather(cfg)
    s = Setup(opts)
    try:
        actions, notes = s.run(facts)
    except Refused as e:
        print(f"qemu-lab setup: {e}", file=sys.stderr)
        return 2
    s.summary(actions, notes)
    if not opts.dry_run:
        print("\nqemu-lab doctor")
        report(cfg)
    return 1 if s.failed else 0
