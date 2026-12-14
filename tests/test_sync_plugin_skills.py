#!/usr/bin/env python3
"""Unit and concurrency tests for dotfiles/bin/sync-plugin-skills."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "bin" / "sync-plugin-skills"
_loader = SourceFileLoader("sync_plugin_skills", str(SCRIPT_PATH))
_spec = spec_from_loader(_loader.name, _loader)
assert _spec is not None
sps = module_from_spec(_spec)
sys.modules[_loader.name] = sps
_loader.exec_module(sps)


def make_skill(root: Path, name: str, body: str = "# Skill\n", extra_files: dict[str, str] | None = None) -> Path:
    sdir = root / name
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test {name}\n---\n{body}", encoding="utf-8")
    for rel, content in (extra_files or {}).items():
        fp = sdir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    return sdir


def write_installed_plugins(paths: sps.SyncPaths, plugins: dict[str, Path]) -> None:
    paths.installed_plugins.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "plugins": {
            key: [{"installPath": str(install_path)}]
            for key, install_path in plugins.items()
        }
    }
    paths.installed_plugins.write_text(json.dumps(payload), encoding="utf-8")


def write_settings(paths: sps.SyncPaths, enabled_plugins: dict[str, bool]) -> None:
    paths.claude_settings.parent.mkdir(parents=True, exist_ok=True)
    paths.claude_settings.write_text(json.dumps({"enabledPlugins": enabled_plugins}), encoding="utf-8")


class SyncPluginSkillsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.paths = sps.SyncPaths.from_home(self.home)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create_plugin(self, marketplace: str, plugin: str, version: str, skills: dict[str, str]) -> Path:
        install_path = self.paths.claude_dir / "plugins" / "cache" / marketplace / plugin / version
        for sname, body in skills.items():
            make_skill(install_path / "skills", sname, body=body)
        return install_path

    def test_materializes_outside_claude_and_writes_skills_json(self) -> None:
        p1 = self._create_plugin("papershop", "elicit", "0.4.3", {"elicit": "v1\n"})
        write_installed_plugins(self.paths, {"elicit@papershop": p1})

        rc = sps.run_sync(self.paths, quiet=True)
        self.assertEqual(rc, 0)

        agent_link = self.paths.agents_skills / "elicit"
        self.assertTrue(agent_link.is_symlink())
        self.assertTrue(os.readlink(agent_link).startswith("../.materialized/elicit-"))
        self.assertFalse(sps.is_under_dir(agent_link.resolve(), self.paths.claude_dir))
        self.assertTrue(sps.is_under_dir(agent_link.resolve(), self.paths.materialized_dir))

        # skills.json registers ~/.agents/skills; no symlink created inside ~/.gemini/config/skills/
        data = json.loads(self.paths.gemini_skills_json.read_text(encoding="utf-8"))
        self.assertIn({"path": "~/.agents/skills"}, data["entries"])
        self.assertFalse((self.paths.gemini_skills / "elicit").exists())

        issues, _ = sps.run_check(self.paths, frozenset())
        self.assertEqual(issues, [])

    def test_prunes_legacy_gemini_mirror_symlinks_and_preserves_real_dirs(self) -> None:
        p1 = self._create_plugin("papershop", "prose", "0.6.0", {"prose": "v1\n"})
        write_installed_plugins(self.paths, {"prose@papershop": p1})
        self.paths.agents_skills.mkdir(parents=True, exist_ok=True)
        self.paths.gemini_skills.mkdir(parents=True, exist_ok=True)
        os.symlink(p1 / "skills" / "prose", self.paths.agents_skills / "prose")
        os.symlink("../../../.agents/skills/prose", self.paths.gemini_skills / "prose")
        real_gemini_skill = make_skill(self.paths.gemini_skills, "local-gemini", body="keep\n")

        rc = sps.run_sync(self.paths, quiet=True)
        self.assertEqual(rc, 0)
        self.assertFalse(sps.is_under_dir((self.paths.agents_skills / "prose").resolve(), self.paths.claude_dir))
        self.assertFalse((self.paths.gemini_skills / "prose").is_symlink())
        self.assertTrue(real_gemini_skill.is_dir())
        issues, _ = sps.run_check(self.paths, frozenset())
        self.assertEqual(issues, [])

    def test_preserves_existing_custom_skills_json_entries(self) -> None:
        self.paths.gemini_config_dir.mkdir(parents=True, exist_ok=True)
        self.paths.gemini_skills_json.write_text(
            json.dumps({"entries": [{"path": "~/extra-skills"}]}), encoding="utf-8"
        )
        self.assertEqual(sps.run_sync(self.paths, quiet=True), 0)
        data = json.loads(self.paths.gemini_skills_json.read_text(encoding="utf-8"))
        self.assertEqual(data["entries"], [{"path": "~/extra-skills"}, {"path": "~/.agents/skills"}])

    def test_idempotency_and_fast_cutoff(self) -> None:
        p1 = self._create_plugin("papershop", "prose", "0.6.0", {"prose": "v1\n"})
        write_installed_plugins(self.paths, {"prose@papershop": p1})

        self.assertEqual(sps.run_sync(self.paths, quiet=True), 0)
        manifest_mtime_1 = self.paths.manifest_file.stat().st_mtime_ns

        t0 = time.monotonic()
        self.assertEqual(sps.run_sync(self.paths, quiet=True), 0)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        manifest_mtime_2 = self.paths.manifest_file.stat().st_mtime_ns

        self.assertEqual(manifest_mtime_1, manifest_mtime_2)
        self.assertLess(elapsed_ms, 100.0)

    def test_version_bump_swaps_atomically_and_gcs_old_generation(self) -> None:
        p1 = self._create_plugin("papershop", "elicit", "0.4.3", {"elicit": "v1\n"})
        write_installed_plugins(self.paths, {"elicit@papershop": p1})
        sps.run_sync(self.paths, quiet=True)
        old_target = os.readlink(self.paths.agents_skills / "elicit")

        p2 = self._create_plugin("papershop", "elicit", "0.4.4", {"elicit": "v2\n"})
        write_installed_plugins(self.paths, {"elicit@papershop": p2})
        sps.run_sync(self.paths, force=True, quiet=True)
        new_target = os.readlink(self.paths.agents_skills / "elicit")

        self.assertNotEqual(old_target, new_target)
        self.assertIn("v2", (self.paths.agents_skills / "elicit" / "SKILL.md").read_text(encoding="utf-8"))
        store_dirs = [p.name for p in self.paths.materialized_dir.iterdir() if not p.name.startswith(".")]
        self.assertEqual(len(store_dirs), 1)

    def test_disabled_plugin_pruned_while_unmanaged_untouched(self) -> None:
        p1 = self._create_plugin("papershop", "dare", "0.3.0", {"dare": "v1\n"})
        write_installed_plugins(self.paths, {"dare@papershop": p1})
        unmanaged = make_skill(self.paths.agents_skills, "deep-research", body="custom\n")

        sps.run_sync(self.paths, quiet=True)
        self.assertTrue((self.paths.agents_skills / "dare").is_symlink())

        write_settings(self.paths, {"dare@papershop": False})
        sps.run_sync(self.paths, force=True, quiet=True)

        self.assertFalse((self.paths.agents_skills / "dare").exists())
        self.assertFalse((self.paths.agents_skills / "dare").is_symlink())
        self.assertEqual(list(self.paths.materialized_dir.iterdir()), [])
        self.assertTrue(unmanaged.is_dir())

    def test_no_claude_double_loading_with_sync_claude_skills(self) -> None:
        p1 = self._create_plugin("papershop", "prose", "0.6.0", {"prose": "v1\n"})
        write_installed_plugins(self.paths, {"prose@papershop": p1})
        make_skill(self.paths.agents_skills, "deep-research", body="portable\n")

        sps.run_sync(self.paths, sync_claude_skills=True, quiet=True)

        self.assertFalse((self.paths.claude_skills / "prose").exists())
        self.assertTrue((self.paths.claude_skills / "deep-research").is_symlink())
        issues, _ = sps.run_check(self.paths, frozenset())
        self.assertEqual(issues, [])

    def test_nix_store_symlinks_never_clobbered(self) -> None:
        nix_entry = sps.DirEntryState(
            name="prose",
            path=self.paths.agents_skills / "prose",
            is_symlink=True,
            link_target="/nix/store/abc123-papershop/prose/skills/prose",
            exists=True,
            is_dir=True,
            has_skill_md=True,
            resolved=Path("/nix/store/abc123-papershop/prose/skills/prose"),
        )
        src = sps.PluginSkillSource(
            skill_name="prose",
            plugin_key="prose@papershop",
            install_path=self.paths.claude_dir / "plugins/cache/papershop/prose/0.6.0",
            source_dir=self.paths.claude_dir / "plugins/cache/papershop/prose/0.6.0/skills/prose",
            tree_hash="deadbeef" * 8,
        )
        plan = sps.build_plan(
            paths=self.paths,
            plugin_sources=[src],
            manifest=sps.SyncManifest(),
            agents_entries={"prose": nix_entry},
            gemini_entries={},
            claude_entries={},
            existing_store_dirs=frozenset(),
            gemini_skills_json_data={"entries": [{"path": "~/.agents/skills"}]},
            gemini_skills_json_is_nix=True,
        )
        self.assertEqual(plan.mutating_actions, ())

    def test_dry_run_makes_zero_writes(self) -> None:
        p1 = self._create_plugin("papershop", "elicit", "0.4.3", {"elicit": "v1\n"})
        write_installed_plugins(self.paths, {"elicit@papershop": p1})

        rc = sps.run_sync(self.paths, dry_run=True, quiet=True)
        self.assertEqual(rc, 0)
        self.assertFalse(self.paths.manifest_file.exists())
        self.assertFalse(self.paths.materialized_dir.exists())
        self.assertFalse(self.paths.agents_skills.exists())
        self.assertFalse(self.paths.gemini_skills_json.exists())

    def test_check_flags_claude_leak_agy_escape_duplicate_and_portability(self) -> None:
        p1 = self._create_plugin(
            "papershop",
            "visually-explain",
            "0.1.0",
            {"visually-explain": "Run ${CLAUDE_PLUGIN_ROOT}/bin/tool or ../../DESIGN.md\n"},
        )
        write_installed_plugins(self.paths, {"visually-explain@papershop": p1})
        sps.run_sync(self.paths, quiet=True)

        secret_skill = make_skill(self.paths.claude_skills, "private-skill", body="secret\n")
        os.symlink(secret_skill, self.paths.agents_skills / "private-skill")
        make_skill(self.paths.claude_skills, "visually-explain", body="dup\n")
        self.paths.gemini_skills.mkdir(parents=True, exist_ok=True)
        os.symlink(self.paths.agents_skills / "visually-explain", self.paths.gemini_skills / "visually-explain")

        issues, _ = sps.run_check(self.paths, frozenset())
        cats = {i.category for i in issues}
        self.assertIn("claude_boundary", cats)
        self.assertIn("agy_symlink_escape", cats)
        self.assertIn("duplicate_claude_skill", cats)
        self.assertIn("portability", cats)

    def test_concurrent_runs_under_flock(self) -> None:
        p1 = self._create_plugin("papershop", "elicit", "0.4.3", {"elicit": "v1\n"})
        p2 = self._create_plugin("cloudflare", "cloudflare", "1.0.0", {"wrangler": "w1\n", "workers": "w2\n"})
        write_installed_plugins(self.paths, {"elicit@papershop": p1, "cloudflare@cloudflare": p2})

        def worker(_i: int) -> int:
            return sps.run_sync(self.paths, force=True, quiet=True)

        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(worker, range(10)))

        self.assertEqual(results, [0] * 10)
        issues, _ = sps.run_check(self.paths, frozenset())
        self.assertEqual(issues, [])

    def test_readonly_source_files_can_be_garbage_collected(self) -> None:
        p1 = self._create_plugin("papershop", "ro", "0.1.0", {"ro": "readonly\n"})
        ro_skill = p1 / "skills" / "ro"
        os.chmod(ro_skill / "SKILL.md", 0o444)
        os.chmod(ro_skill, 0o555)
        try:
            write_installed_plugins(self.paths, {"ro@papershop": p1})
            self.assertEqual(sps.run_sync(self.paths, quiet=True), 0)
            write_settings(self.paths, {"ro@papershop": False})
            self.assertEqual(sps.run_sync(self.paths, force=True, quiet=True), 0)
            self.assertEqual(list(self.paths.materialized_dir.iterdir()), [])
        finally:
            os.chmod(ro_skill, 0o755)
            os.chmod(ro_skill / "SKILL.md", 0o644)


if __name__ == "__main__":
    unittest.main()
