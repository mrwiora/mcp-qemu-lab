# Contributing

Bug reports, feedback from agent sessions and pull requests are welcome.

## Development setup

```sh
git clone https://github.com/mrwiora/mcp-qemu-lab && cd mcp-qemu-lab
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]' -c constraints.txt   # the tested dependency set
.venv/bin/qemu-lab doctor
```

`pyproject.toml` declares compatible dependency ranges; `constraints.txt` pins the set the tests ran
with. Update it with `pip freeze` when you bump a dependency.

## Tests

```sh
.venv/bin/ruff check .
.venv/bin/pytest                      # unit tests: hermetic, no VMs, no fixed ports
.venv/bin/pytest -m integration -s    # boots real VMs: needs /dev/kvm, QEMU, OVMF and pool images
.venv/bin/python tests/acceptance.py  # every image in the pool, end to end
```

CI runs lint and unit tests on Python 3.12–3.14. Hosted runners have no KVM, so integration tests run
only locally; please say in the pull request which of them you ran.

Integration tests start their own daemon with a temporary state directory and never touch a running
`qemu-lab` service or its VMs.

## Images

`images/` holds the mkosi recipes (also shipped in the wheel). Build into the pool with
`images/build.sh debian minimal` in a checkout or `qemu-lab images build debian minimal` from an
install; see [docs/images.md](docs/images.md).

## Generated files

The skill copies are generated; regenerate them after changing tools or `mcp_qemu_lab/skill.py`
(a unit test checks they are current):

```sh
.venv/bin/qemu-lab skill --agent claude > plugins/qemu-lab/skills/qemu-lab/SKILL.md
.venv/bin/qemu-lab skill --agent pi > pi/skills/qemu-lab/SKILL.md
```

Keep the version in `mcp_qemu_lab/__init__.py`, `package.json`, `server.json` and
`plugins/qemu-lab/.claude-plugin/plugin.json` in step (also checked by a test).

## License

By contributing you agree that your contributions are licensed under GPL-3.0-or-later.
