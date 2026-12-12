"""`cna module list` reads the real module registry (CORE T-714).

`cna.modules.registry` had no caller anywhere in the repository while
`cna module list` printed `Phase A: TODO — module registry display`. T-714
wired the command to the registry, which also means a malformed `module.yaml`
now reaches an operator's terminal — so the loading and rendering paths are
tested against manifests that are not well-formed, not only against the eight
good ones in the tree.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from cna.cli.commands.module_cmd import module
from cna.modules import registry
from cna.modules.registry import get_installed_modules, list_all_modules


def _write_manifest(modules_dir, name: str, body: str) -> None:
    directory = modules_dir / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "module.yaml").write_text(body, encoding="utf-8")


@pytest.fixture
def fake_modules_dir(tmp_path, monkeypatch):
    """Point the registry at a throwaway modules tree."""
    monkeypatch.setattr(registry, "MODULES_DIR", tmp_path)
    return tmp_path


# ── the command renders whatever the registry returns ───────────────────────


class TestModuleListCommand:
    def test_list_names_every_manifest_the_registry_finds(self):
        result = CliRunner().invoke(module, ["list"])

        assert result.exit_code == 0, result.output
        manifests = list_all_modules()
        assert manifests, "the registry found no manifests at all"
        for manifest in manifests:
            assert manifest["name"] in result.output, (
                f"`cna module list` did not name the {manifest['name']} module. "
                f"It must render whatever cna.modules.registry returns, not a "
                f"hardcoded list."
            )

    def test_list_distinguishes_installed_from_available(self):
        result = CliRunner().invoke(module, ["list"])

        assert result.exit_code == 0, result.output
        assert "installed" in result.output
        assert "available" in result.output

        installed = get_installed_modules()
        # network and security are the two shipping discovery modules.
        assert "network" in installed
        assert "security" in installed

    def test_list_no_longer_prints_the_phase_a_placeholder(self):
        result = CliRunner().invoke(module, ["list"])

        assert result.exit_code == 0, result.output
        assert "TODO" not in result.output

    def test_list_reports_an_empty_registry_instead_of_an_empty_table(self, fake_modules_dir):
        result = CliRunner().invoke(module, ["list"])

        assert result.exit_code == 0, result.output
        assert "No module manifests found" in result.output


# ── a malformed manifest must not take the command down ─────────────────────


class TestMalformedManifests:
    def test_an_empty_manifest_is_skipped_not_fatal(self, fake_modules_dir):
        _write_manifest(fake_modules_dir, "empty", "# nothing here\n")
        _write_manifest(fake_modules_dir, "good", "name: good\nstatus: installed\n")

        assert [m["name"] for m in list_all_modules()] == ["good"]
        assert get_installed_modules() == ["good"]

    def test_a_sequence_manifest_is_skipped_not_fatal(self, fake_modules_dir):
        _write_manifest(fake_modules_dir, "seq", "- one\n- two\n")
        _write_manifest(fake_modules_dir, "good", "name: good\nstatus: installed\n")

        assert [m["name"] for m in list_all_modules()] == ["good"]

    def test_unparseable_yaml_is_skipped_not_fatal(self, fake_modules_dir):
        _write_manifest(fake_modules_dir, "broken", "name: [unclosed\n")
        _write_manifest(fake_modules_dir, "good", "name: good\nstatus: installed\n")

        assert [m["name"] for m in list_all_modules()] == ["good"]

    def test_a_manifest_without_a_name_does_not_break_sorting_or_install_list(
        self, fake_modules_dir
    ):
        _write_manifest(fake_modules_dir, "nameless", "status: installed\n")
        _write_manifest(fake_modules_dir, "good", "name: good\nstatus: installed\n")

        assert len(list_all_modules()) == 2
        # The nameless one is dropped from the installed list, not crashed on.
        assert get_installed_modules() == ["good"]

    def test_non_ascii_manifest_text_is_read_as_utf8(self, fake_modules_dir):
        _write_manifest(
            fake_modules_dir,
            "accented",
            "name: accented\nstatus: installed\ndisplay_name: Évaluation réseau\n",
        )

        assert list_all_modules()[0]["display_name"] == "Évaluation réseau"

    def test_list_renders_awkward_manifest_values_without_raising(self, fake_modules_dir):
        # A float version, a scalar depends_on, an unknown status, and a
        # display_name full of rich markup characters.
        _write_manifest(
            fake_modules_dir,
            "awkward",
            "name: awkward\n"
            "version: 1.0\n"
            "status: [not, a, string]\n"
            "depends_on: network\n"
            "display_name: '[bold]not markup[/]'\n",
        )

        result = CliRunner().invoke(module, ["list"])

        assert result.exit_code == 0, result.output
        assert result.exception is None
        assert "awkward" in result.output
        assert "unknown" in result.output
        # `depends_on: network` is one dependency, not seven characters.
        assert "n, e, t" not in result.output
