import importlib.util
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock


PATH = Path(__file__).with_name("deploy.py")
SPEC = importlib.util.spec_from_file_location("visual_guides_deploy", PATH)
deploy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deploy)


OLD_PREVIOUS = "b" * 24
# Oldest first.
OTHERS = tuple(digit * 24 for digit in "4213")


class InstalledProjectCase(unittest.TestCase):
    @contextmanager
    def installed_project(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            source = workspace / "source"
            source.mkdir()
            (source / "app.py").write_text("pass\n")
            (source / "visual-guides.service").write_text(deploy.UNIT_TEMPLATE)
            manifest = deploy.build_manifest(source)
            root = workspace / "live"
            releases = root / "releases"
            releases.mkdir(parents=True)
            deploy.extract_release(io.BytesIO(deploy.make_archive(source, manifest)),
                                   manifest, releases / manifest["release"])
            (releases / OLD_PREVIOUS).mkdir()
            (root / "current").symlink_to(f"releases/{manifest['release']}")
            (root / "previous").symlink_to(f"releases/{OLD_PREVIOUS}")
            marker = root / ".managed-by-visual-guides-deploy"
            marker.write_text("schema=1\n")
            unit = workspace / "visual-guides.service"
            unit.write_text(deploy.UNIT_TEMPLATE)

            def systemctl(*args, **kwargs):
                return mock.Mock(stdout={"is-active": "active", "is-enabled": "enabled"}
                                 .get(args[0], ""), returncode=0)

            with mock.patch.multiple(deploy, ROOT=root, RELEASES=releases,
                                     CURRENT=root / "current", PREVIOUS=root / "previous",
                                     UNIT_PATH=unit, OWNER_MARKER=marker,
                                     DEPLOY_LOCK=workspace / "deploy.lock"), \
                    mock.patch.object(deploy, "systemctl", side_effect=systemctl) as system, \
                    mock.patch.object(deploy, "listener_owner", return_value="owned listener"):
                yield manifest, root, system


class DeployTests(InstalledProjectCase):
    def test_unchanged_healthy_deployment_preserves_rollback_without_restart(self):
        with self.installed_project() as (manifest, root, system), \
                mock.patch.object(deploy, "health_ok", return_value=True), \
                mock.patch.object(deploy, "ensure_private_token") as token:
            previous = (root / "previous").readlink()
            result = deploy.remote_apply(manifest)
            self.assertEqual(result["current"], f"releases/{manifest['release']}")
            self.assertEqual((root / "previous").readlink(), previous)
            self.assertEqual([call.args[0] for call in system.call_args_list],
                             ["is-active", "is-enabled"])
            token.assert_not_called()

    def test_unchanged_deployment_still_rejects_tampered_installed_content(self):
        with self.installed_project() as (manifest, root, system), \
                mock.patch.object(deploy, "health_ok", return_value=True) as health:
            (root / "current" / "app.py").write_text("unexpected code\n")
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                deploy.remote_apply(manifest)
            health.assert_not_called()
            self.assertEqual([call.args[0] for call in system.call_args_list],
                             ["is-active", "is-enabled"])

    def test_repairing_same_release_keeps_prior_rollback(self):
        with self.installed_project() as (manifest, root, system), \
                mock.patch.object(deploy, "health_ok", side_effect=[False, True]) as health, \
                mock.patch.object(deploy, "ensure_private_token"), \
                mock.patch.object(deploy.pwd, "getpwnam"), \
                mock.patch.object(deploy.os, "chown"):
            previous = (root / "previous").readlink()
            deploy.remote_apply(manifest)
            self.assertEqual((root / "previous").readlink(), previous)
            self.assertEqual(sum(call.args[0] == "restart" for call in system.call_args_list), 1)
            self.assertEqual(health.call_args_list, [mock.call(attempts=1), mock.call()])

    def test_artifact_allowlist_excludes_tests_docs_and_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "app.py").write_text("pass\n")
            (root / "worker.py").write_text("pass\n")
            (root / "test_app.py").write_text("secret\n")
            (root / "README.md").write_text("docs\n")
            (root / "api-token").write_text("secret\n")
            (root / "static").mkdir()
            (root / "static/index.html").write_text("ok\n")
            (root / "static/instructions.txt").write_text("ok\n")
            (root / "static/cache.tmp").write_text("no\n")
            self.assertEqual(
                deploy.artifact_paths(root),
                ["app.py", "static/index.html", "static/instructions.txt", "worker.py"],
            )

    def test_unit_has_fixed_safe_process_contract(self):
        unit = deploy.UNIT_TEMPLATE
        self.assertIn("User=pi", unit)
        self.assertIn("/usr/bin/python3 /home/pi/visual-guides/current/app.py --bind 0.0.0.0 --port 8791", unit)
        self.assertIn("--static-root /home/pi/visual-guides/current/static", unit)
        self.assertIn("--token-file /home/pi/.config/visual-guides/api-token", unit)
        self.assertNotIn("Environment=", unit)
        self.assertNotIn("gpio", unit.lower())

    def test_listener_discovery_fails_closed(self):
        result = mock.Mock(returncode=1, stderr="ss failed", stdout="")
        with mock.patch.object(deploy.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(RuntimeError, "listener discovery failed"):
                deploy.listener_owner()

    def test_reused_release_verifies_every_file_and_rejects_extras(self):
        with tempfile.TemporaryDirectory() as directory:
            release = Path(directory)
            app_data = b"pass\n"
            manifest = {
                "schema": 1,
                "files": {"app.py": deploy.sha256(app_data)},
                "unit_sha256": "0" * 64,
            }
            manifest["release"] = deploy.sha256(deploy.canonical(manifest))[:24]
            (release / "app.py").write_bytes(app_data)
            (release / "manifest.json").write_bytes(deploy.canonical(manifest) + b"\n")
            deploy.verify_release(release, manifest)
            (release / "app.py").write_bytes(b"tampered\n")
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                deploy.verify_release(release, manifest)
            (release / "app.py").write_bytes(app_data)
            (release / "extra.py").write_text("unexpected\n")
            with self.assertRaisesRegex(ValueError, "file set"):
                deploy.verify_release(release, manifest)

    def test_restore_deployment_restores_links_unit_and_service_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            current = root / "current"
            previous = root / "previous"
            unit = root / "visual-guides.service"
            current.symlink_to("releases/new")
            previous.symlink_to("releases/old")
            unit.write_text("new unit")
            before = {
                "current": "releases/old",
                "previous": "releases/older",
                "enabled": "enabled",
                "active": "active",
            }
            with mock.patch.multiple(
                deploy, CURRENT=current, PREVIOUS=previous, UNIT_PATH=unit
            ):
                with mock.patch.object(deploy, "systemctl") as systemctl:
                    deploy.restore_deployment(before, b"prior unit")

            self.assertEqual(current.readlink().as_posix(), "releases/old")
            self.assertEqual(previous.readlink().as_posix(), "releases/older")
            self.assertEqual(unit.read_bytes(), b"prior unit")
            self.assertEqual(
                [call.args for call in systemctl.call_args_list],
                [
                    ("daemon-reload",),
                    ("enable", deploy.UNIT_NAME),
                    ("restart", deploy.UNIT_NAME),
                ],
            )


class PruneTests(InstalledProjectCase):
    @contextmanager
    def pi(self, *others):
        """Yield an installed Pi whose linked releases are its oldest ones."""
        with self.installed_project() as (manifest, root, _system), \
                mock.patch.object(deploy, "health_ok", return_value=True) as health, \
                mock.patch.object(deploy, "ensure_private_token"), \
                mock.patch.object(deploy.pwd, "getpwnam"), \
                mock.patch.object(deploy.os, "chown"):
            for name in others:
                (root / "releases" / name / "static").mkdir(parents=True)
                (root / "releases" / name / "static/index.html").write_text("old\n")
            for age, name in enumerate([*reversed(others), OLD_PREVIOUS, manifest["release"]]):
                os.utime(root / "releases" / name, (1_000_000 - age, 1_000_000 - age))
            yield manifest, root, health

    def remote(self, mode, manifest, archive=b""):
        """Run the Pi side through the same command line that SSH invokes."""
        output = io.StringIO()
        with mock.patch.object(deploy.sys, "stdin", mock.Mock(buffer=io.BytesIO(archive))), \
                redirect_stdout(output):
            deploy.main([f"--remote-{mode}", "--manifest", deploy.canonical(manifest).decode()])
        return json.loads(output.getvalue())

    def new_release(self, root):
        source = root.parent / "source"
        (source / "app.py").write_text("print('changed')\n")
        manifest = deploy.build_manifest(source)
        return manifest, deploy.make_archive(source, manifest)

    def names(self, root):
        return {path.name for path in (root / "releases").iterdir()}

    def test_unchanged_deploy_prunes_all_but_links_and_newest_other(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            links = (root / "current").readlink(), (root / "previous").readlink()
            report = self.remote("apply", manifest)["prune"]
            # The linked releases are the oldest here and still survive.
            self.assertEqual(self.names(root), {manifest["release"], OLD_PREVIOUS, OTHERS[-1]})
            self.assertEqual(((root / "current").readlink(), (root / "previous").readlink()), links)
            self.assertEqual(report["pruned"], sorted(OTHERS[:-1]))
            self.assertEqual(set(report["kept"]), self.names(root))
            self.assertEqual((report["limit"], report["found"], report["failed"]), (3, 6, {}))

    def test_changed_deploy_keeps_new_current_and_rollback_target(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            changed, archive = self.new_release(root)
            preview = self.remote("check", changed)["prune"]
            report = self.remote("apply", changed, archive)["prune"]
            self.assertEqual(self.names(root), {changed["release"], manifest["release"], OTHERS[-1]})
            self.assertEqual(os.readlink(root / "current"), f"releases/{changed['release']}")
            self.assertEqual(os.readlink(root / "previous"), f"releases/{manifest['release']}")
            self.assertEqual(preview["would_prune"], report["pruned"])
            self.assertEqual(preview["would_keep"], report["kept"])

    def test_reapplied_release_counts_as_recent(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            changed, archive = self.new_release(root)
            source = root.parent / "source"
            old = root / "releases" / changed["release"]
            deploy.extract_release(io.BytesIO(archive), changed, old)
            os.utime(old, (1, 1))
            self.remote("apply", changed)
            for text in ("second\n", "third\n"):
                (source / "app.py").write_text(text)
                latest = deploy.build_manifest(source)
                self.remote("apply", latest, deploy.make_archive(source, latest))
            self.assertIn(changed["release"], self.names(root))
            self.assertEqual(len(self.names(root)), 3)

    def test_failed_deploy_prunes_nothing(self):
        with self.pi(*OTHERS) as (_manifest, root, health):
            before = self.names(root)
            changed, archive = self.new_release(root)
            health.return_value = False
            with self.assertRaisesRegex(RuntimeError, "restored previous state"):
                self.remote("apply", changed, archive)
            self.assertLessEqual(before, self.names(root))

    def test_check_deletes_nothing(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            before = sorted(root.rglob("*"))
            report = self.remote("check", manifest)["prune"]
            self.assertEqual(sorted(root.rglob("*")), before)
            self.assertEqual((report["found"], report["would_prune"]), (6, sorted(OTHERS[:-1])))

    def test_within_limit_is_a_no_op(self):
        for others in ((), OTHERS[:1]):
            with self.subTest(others=others), self.pi(*others) as (manifest, root, _health):
                before = self.names(root)
                self.assertEqual(self.remote("apply", manifest)["prune"]["pruned"], [])
                self.assertEqual(self.names(root), before)

    def test_unrecognised_entries_and_symlinks_are_left_alone(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            outside = root.parent / "outside"
            outside.mkdir()
            (outside / "keep.txt").write_text("keep\n")
            releases = root / "releases"
            (releases / ("9" * 24)).symlink_to(outside)
            (releases / ("8" * 24)).write_text("a file named like a release\n")
            (releases / f".{'7' * 24}.pruning").symlink_to(outside)
            (releases / f".{'6' * 24}.42.incoming").mkdir()
            (releases / "backup").mkdir()
            (releases / ("A" * 24)).mkdir()
            strangers = self.names(root) - {*OTHERS, OLD_PREVIOUS, manifest["release"]}
            report = self.remote("apply", manifest)["prune"]
            self.assertEqual(set(report["unrecognised"]), strangers)
            self.assertEqual(len(strangers), 6)
            self.assertLessEqual(strangers, self.names(root))
            self.assertEqual((outside / "keep.txt").read_text(), "keep\n")
            self.assertEqual(report["pruned"], sorted(OTHERS[:-1]))

    def test_symlink_inside_a_pruned_release_is_not_followed(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            outside = root.parent / "outside"
            outside.mkdir()
            (outside / "keep.txt").write_text("keep\n")
            oldest = root / "releases" / OTHERS[0]
            (oldest / "link").symlink_to(outside)
            os.utime(oldest, (1, 1))
            self.assertIn(OTHERS[0], self.remote("apply", manifest)["prune"]["pruned"])
            self.assertTrue((outside / "keep.txt").is_file())

    def test_interrupted_prune_is_finished_by_the_next_deploy(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            with mock.patch("shutil.rmtree", side_effect=OSError("card error")):
                report = self.remote("apply", manifest)["prune"]
            self.assertEqual(sorted(report["failed"]), sorted(OTHERS[:-1]))
            self.assertEqual(report["pruned"], [])
            self.assertFalse(self.names(root) & set(OTHERS[:-1]))
            self.remote("apply", manifest)
            self.assertEqual(self.names(root), {manifest["release"], OLD_PREVIOUS, OTHERS[-1]})

    def test_untrusted_layout_refuses_to_prune_without_failing_the_deploy(self):
        def current_through_symlink(root):
            release = root / os.readlink(root / "current")
            release.rename(root.parent / "elsewhere")
            release.symlink_to(root.parent / "elsewhere")

        def releases_symlink(root):
            (root / "releases").rename(root.parent / "elsewhere")
            (root / "releases").symlink_to(root.parent / "elsewhere")

        for tamper in (current_through_symlink, releases_symlink):
            with self.subTest(tamper.__name__), self.pi(*OTHERS) as (manifest, root, _health):
                tamper(root)
                before = self.names(root)
                result = self.remote("apply", manifest)
                self.assertIn("ValueError", result["prune"]["error"])
                self.assertEqual(result["current"], f"releases/{manifest['release']}")
                self.assertEqual(self.names(root), before)

    def test_concurrent_deployment_is_refused(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            before = self.names(root)
            with deploy.deployment_lock(), self.assertRaisesRegex(RuntimeError, "another deployment"):
                self.remote("apply", manifest)
            self.assertEqual(self.names(root), before)

    def test_mac_side_prints_the_outcome(self):
        def report(**fields):
            return {"limit": 3, "found": 6, "unrecognised": [], **fields}

        cases = (
            ("check", report(would_prune=["a", "b"], would_keep=["c"]), "6 on the Pi; a deploy would prune 2"),
            ("apply", report(pruned=["a"], kept=["b"], failed={"c": "card error"}),
             "WARNING: could not prune c: card error"),
            ("apply", {"limit": 3, "error": "ValueError: bad link"}, "WARNING: releases were not pruned"),
        )
        for action, prune, expected in cases:
            errors = io.StringIO()
            with self.subTest(expected), mock.patch.object(deploy, "run_ssh", return_value={"prune": prune}), \
                    redirect_stdout(io.StringIO()) as output, redirect_stderr(errors):
                deploy.main([action])
                self.assertEqual(json.loads(output.getvalue())["remote"]["prune"], prune)
                self.assertIn(expected, errors.getvalue())


if __name__ == "__main__":
    unittest.main()
