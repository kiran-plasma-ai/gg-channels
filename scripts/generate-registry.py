#!/usr/bin/env python3
"""
Registry Generator for gg-channels

Generates REGISTRY.md from gg-channels project structure.
Provides a complete overview of modules, adapters, and architecture.

Usage:
    python scripts/generate-registry.py [--verbose] [--check]

Options:
    --verbose    Show detailed output
    --check      Run validation checks after generation
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT_DIR / "src"))


def get_modules() -> dict[str, ModuleInfo]:
    """Collect module information from the source tree."""
    modules: dict[str, ModuleInfo] = {}
    src_dir = ROOT_DIR / "src" / "ggchannels"

    for mod in src_dir.glob("*.py"):
        name = mod.stem
        if name == "__init__" or name.startswith("__"):
            continue
        modules[name] = ModuleInfo(
            name=name,
            path=mod.relative_to(ROOT_DIR),
            purpose=get_module_purpose(mod),
            layer="Top",
        )

    core_dir = src_dir / "core"
    if core_dir.exists():
        for mod in core_dir.glob("*.py"):
            if mod.stem == "__init__":
                continue
            modules[f"core.{mod.stem}"] = ModuleInfo(
                name=mod.stem,
                path=mod.relative_to(ROOT_DIR),
                purpose=get_module_purpose(mod),
                layer="Core",
            )

    for adapter in ["telegram", "voice"]:
        adapter_dir = src_dir / adapter
        if adapter_dir.exists():
            for mod in adapter_dir.glob("*.py"):
                if mod.stem == "__init__":
                    continue
                modules[f"{adapter}.{mod.stem}"] = ModuleInfo(
                    name=mod.stem,
                    path=mod.relative_to(ROOT_DIR),
                    purpose=get_module_purpose(mod),
                    layer=adapter.capitalize(),
                )

    return modules


def get_module_purpose(path: Path) -> str:
    """Extract purpose from module docstring."""
    try:
        content = path.read_text()
        if '"""' in content:
            start = content.index('"""') + 3
            end = content.index('"""', start)
            doc = content[start:end].strip()
            first_line = doc.split("\n")[0].strip()
            if len(first_line) > 80:
                return first_line[:77] + "..."
            return first_line
    except (ValueError, OSError):
        pass
    return f"{path.stem} module"


def get_re_exports() -> list[str]:
    """Get list of things re-exported from gg-channels.core.__init__."""
    init_path = ROOT_DIR / "src" / "ggchannels" / "core" / "__init__.py"
    exports: list[str] = []
    try:
        content = init_path.read_text()
        in_all = False
        for line in content.split("\n"):
            if "__all__" in line:
                in_all = True
                continue
            if in_all:
                if "]" in line:
                    break
                match = re.search(r'"([^"]+)"', line)
                if match:
                    exports.append(match.group(1))
    except OSError:
        pass
    return exports


def generate_registry() -> str:
    """Generate the registry markdown content."""
    modules = get_modules()
    re_exports = get_re_exports()

    output = []
    output.append("# gg-channels Registry\n")
    output.append("\n")
    output.append(
        "Complete architecture overview of gg-channels - Telegram and Voice adapters for GitGantt sessions. "
        "Uses gg-core as single source of truth for shared functionality.\n"
    )
    output.append("\n")
    output.append(
        "> **AGENT INSTRUCTION**: gg-channels imports shared logic from `gg_core.core`. "
        "Only put channel-specific code here (formatters, deduplication). "
        "Follow the module structure documented below.\n"
    )
    output.append("\n")

    output.append("## Module Architecture\n")
    output.append("\n")
    output.append("| Module | Layer | Purpose |\n")
    output.append("|--------|-------|--------|\n")

    layers = {"Top": [], "Core": [], "Telegram": [], "Voice": []}
    for _name, mod in sorted(modules.items()):
        layers.setdefault(mod.layer, []).append(mod)

    for layer, mods in layers.items():
        for mod in mods:
            output.append(f"| {mod.name} | {layer} | {mod.purpose} |\n")

    output.append("\n")

    output.append("## Re-exports from gg-core\n")
    output.append("\n")
    output.append("These are re-exported from `ggchannels.core` for convenience:\n")
    output.append("\n")

    categories = {
        "Agent inference": [],
        "Extraction": [],
        "Tmux utilities (raw)": [],
        "Tmux wrappers (error-handling)": [],
        "Cleaning types": [],
    }
    for name in re_exports:
        if name in (
            "infer_agent",
            "infer_agent_from_window",
            "normalize_agent",
            "DEFAULT_AGENT",
        ):
            categories["Agent inference"].append(name)
        elif name in (
            "extract_agent_output",
            "extract_since_last_input",
            "detect_state_from_lines",
            "is_working_from_lines",
            "is_idle_from_lines",
        ):
            categories["Extraction"].append(name)
        elif name in ("capture_pane", "get_pane", "send_keys"):
            categories["Tmux utilities (raw)"].append(name)
        elif name in ("capture_tmux", "send_to_tmux"):
            categories["Tmux wrappers (error-handling)"].append(name)
        elif name in ("AgentState", "CleanedLine", "LineType"):
            categories["Cleaning types"].append(name)

    for cat, items in categories.items():
        if items:
            output.append(f"**{cat}**: `{'`, `'.join(items)}`\n")
            output.append("\n")

    known = {name for items in categories.values() for name in items}
    other = [name for name in re_exports if name not in known]
    if other:
        output.append(f"**Other**: `{'`, `'.join(other)}`\n")
        output.append("\n")

    output.append("## Adapters\n")
    output.append("\n")

    adapters = {
        "Telegram": {
            "file": ROOT_DIR / "src" / "ggchannels" / "telegram" / "adapter.py",
            "desc": "Connects Telegram chats to GitGantt sessions. Polls structured transcripts (kimi wire, omp/jcode sessions) and falls back to the tmux pane, then sends to Telegram.",
            "config": [
                ("poll_interval", "3.0", "Seconds between polls"),
                ("cold_start_delay", "15.0", "Skip polls on startup"),
            ],
        },
        "Voice": {
            "file": ROOT_DIR / "src" / "ggchannels" / "voice" / "server.py",
            "desc": "FastAPI WebSocket server for real-time GitGantt interaction. Waits for agent idle, sends responses.",
            "config": [
                ("port", "3456", "WebSocket server port"),
                ("MAX_RESPONSE_WAIT", "90.0", "Max seconds to wait for response"),
            ],
        },
    }

    for name, info in adapters.items():
        output.append(f"### {name}\n")
        output.append("\n")
        output.append(f"{info['desc']}\n")
        output.append("\n")

        output.append("| Config | Default | Description |\n")
        output.append("|--------|---------|------------|\n")
        for key, default, desc in info["config"]:
            output.append(f"| {key} | {default} | {desc} |\n")
        output.append("\n")

    output.append("## Dependencies\n")
    output.append("\n")
    output.append("```\n")

    pyproject = ROOT_DIR / "pyproject.toml"
    if pyproject.exists():
        content = pyproject.read_text()
        in_deps = False
        for line in content.split("\n"):
            if "dependencies" in line and "[" in line:
                in_deps = True
                continue
            if in_deps:
                if line.strip() == "]":
                    break
                if '"' in line:
                    dep = line.strip().strip('",')
                    output.append(f"gg-channels: {dep}\n")

    output.append("```\n")
    output.append("\n")

    output.append("## File Structure\n")
    output.append("\n")
    output.append("```\n")
    output.append("src/ggchannels/\n")

    src_dir = ROOT_DIR / "src" / "ggchannels"
    dirs_shown: set[str] = set()

    for path in sorted(src_dir.rglob("*.py")):
        rel = path.relative_to(src_dir)
        parts = rel.parts
        if parts[-1] == "__init__.py":
            continue
        if parts[0] == "tests":
            continue

        for i in range(len(parts) - 1):
            dir_name = parts[i]
            if dir_name not in dirs_shown:
                output.append(f"  {dir_name}/\n")
                dirs_shown.add(dir_name)

        indent = "  " * len(parts)
        output.append(f"{indent}{parts[-1]}\n")

    output.append("```\n")
    output.append("\n")

    output.append("## Systemd Deployment\n")
    output.append("\n")
    output.append(
        "Bot and voice units live here; `gg@.service` (the tmux session unit) is\n"
        "installed by gg-core and must not be copied from this repository. Upstream\n"
        "units are declarative, so systemd pulls them in via `Requires=`/`After=`:\n"
    )
    output.append("\n")
    output.append("```\n")
    output.append("gg-telegram.service        ──Requires──► gg@gg-voice.service\n")
    output.append("gg-voice.service           ──Requires──► gg@gg-voice.service\n")
    output.append("gg-telegram-docent.service ──Requires──► gg@gg-docent.service\n")
    output.append("\n")
    output.append(
        "gg@<project>.service runs the tmux session + agent; gg-core installs it.\n"
    )
    output.append("```\n")
    output.append("\n")
    output.append("```bash\n")
    output.append("make install          # bots + voice + gg-core wrapper\n")
    output.append("make deploy           # quality gate, rsync, reinstall, restart\n")
    output.append("```\n")
    output.append("\n")
    output.append(
        "Each unit sets `TimeoutStopSec=20` so the adapter's bounded shutdown can\n"
        "drain before systemd escalates to SIGKILL.\n"
    )
    output.append("\n")

    output.append("## Security\n")
    output.append("\n")
    output.append(
        "Both servers bind loopback by default (`GG_TELEGRAM_HEALTH_HOST`,\n"
        "`GG_VOICE_HOST`); the voice socket has no authentication, so expose it only\n"
        "on a trusted network or behind an authenticating proxy. Tokens come from\n"
        "`config/.env` via `EnvironmentFile` and are never committed.\n"
    )
    output.append("\n")
    output.append("### Sandboxing\n")
    output.append("\n")
    output.append(
        "Agents can run inside bubblewrap (`bwrap`): system paths read-only, `/tmp` a\n"
        "tmpfs, only the project and the agent's own state writable.\n"
    )
    output.append("\n")
    output.append("| Feature | Status |\n")
    output.append("|---------|--------|\n")
    output.append("| Filesystem isolation | Restricted to the project directory |\n")
    output.append("| Network access | Allowed (required for APIs) |\n")
    output.append("| System modifications | Blocked |\n")
    output.append("| Cross-project access | Blocked |\n")
    output.append("\n")
    output.append(
        "A sandbox drop-in sets `AGENT_CMD_WRAPPER` (not `AGENT_CMD`), so gg-core's\n"
        "per-session command with its model flag and `--resume <id>` still runs inside\n"
        "the sandbox. See `systemd/user/gg@.service.d/sandbox-*.conf.example`.\n"
    )
    output.append("\n")

    output.append("---\n")
    output.append("\n")
    output.append("*Auto-generated by scripts/generate-registry.py*\n")

    return "".join(output)


def main() -> int:
    """Main entry point."""
    parser = argparse.ArgumentParser(description="Generate gg-channels registry")
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="Show detailed output"
    )
    parser.add_argument(
        "-c", "--check", action="store_true", help="Run validation checks"
    )
    args = parser.parse_args()

    if args.verbose:
        print("Generating gg-channels registry...")

    try:
        content = generate_registry()

        output_path = ROOT_DIR / "REGISTRY.md"
        if args.check:
            current = output_path.read_text() if output_path.exists() else ""
            if current != content:
                print(
                    "ERROR: REGISTRY.md is stale; run scripts/generate-registry.py",
                    file=sys.stderr,
                )
                return 1
            print("REGISTRY.md is up to date")
            return 0

        output_path.write_text(content)

        print(f"Registry generated at {output_path}")

        if args.verbose:
            modules = get_modules()
            re_exports = get_re_exports()
            print(f"  Found {len(modules)} modules")
            print(f"  Found {len(re_exports)} re-exports from gg-core")

        return 0

    except Exception as e:
        print(f"ERROR: {e}")
        if args.verbose:
            import traceback

            traceback.print_exc()
        return 1


class ModuleInfo:
    def __init__(self, name: str, path: Path, purpose: str, layer: str):
        self.name = name
        self.path = path
        self.purpose = purpose
        self.layer = layer


if __name__ == "__main__":
    sys.exit(main())
