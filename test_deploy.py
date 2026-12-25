import importlib.util
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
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

needs_descriptor_delete = unittest.skipUnless(
    deploy.CAN_PRUNE, "descriptor-anchored deletion needs Python 3.11 or newer")


def snapshot(path):
    """Record the type, mtime and content of a directory and everything in it."""
    entries = {}
    for entry in (path, *path.rglob("*")):
        content = (os.readlink(entry) if entry.is_symlink()
                   else entry.read_bytes() if entry.is_file() else None)
        info = entry.lstat()
        entries[entry.relative_to(path).as_posix()] = (info.st_mode, info.st_mtime_ns, content)
    return entries


class InstalledProjectCase(unittest.TestCase):
    @contextmanager
    def installed_project(self):
        with tempfile.TemporaryDirectory() as directory:
            # macOS temporary paths pass through a symlink, which the deployer refuses.
            workspace = Path(directory).resolve()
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

    def contents(self, root, names=None):
        """Snapshot each named release entry, or all of them."""
        return {name: snapshot(root / "releases" / name) for name in names or self.names(root)}

    @needs_descriptor_delete
    def test_unchanged_deploy_prunes_all_but_links_and_newest_other(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            survivors = self.contents(root, [manifest["release"], OLD_PREVIOUS, OTHERS[-1]])
            links = (root / "current").readlink(), (root / "previous").readlink()
            report = self.remote("apply", manifest)["prune"]
            # The linked releases are the oldest here and still survive.
            self.assertEqual(self.contents(root), survivors)
            self.assertEqual(((root / "current").readlink(), (root / "previous").readlink()), links)
            self.assertEqual(report["pruned"], sorted(OTHERS[:-1]))
            self.assertEqual(set(report["kept"]), self.names(root))
            self.assertEqual((report["limit"], report["found"], report["failed"]), (3, 6, {}))

    @needs_descriptor_delete
    def test_changed_deploy_keeps_new_current_and_rollback_target(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            changed, archive = self.new_release(root)
            survivors = self.contents(root, [manifest["release"], OTHERS[-1]])
            preview = self.remote("check", changed)["prune"]
            report = self.remote("apply", changed, archive)["prune"]
            self.assertEqual(self.names(root), {changed["release"], *survivors})
            self.assertEqual(self.contents(root, survivors), survivors)
            deploy.verify_release(root / "releases" / changed["release"], changed)
            self.assertEqual(os.readlink(root / "current"), f"releases/{changed['release']}")
            self.assertEqual(os.readlink(root / "previous"), f"releases/{manifest['release']}")
            self.assertEqual(preview["would_prune"], report["pruned"])
            self.assertEqual(preview["would_keep"], report["kept"])

    @needs_descriptor_delete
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
            before = self.contents(root)
            links = os.readlink(root / "current"), os.readlink(root / "previous")
            changed, archive = self.new_release(root)
            health.return_value = False
            with self.assertRaisesRegex(RuntimeError, "restored previous state"):
                self.remote("apply", changed, archive)
            self.assertEqual(self.contents(root, before), before)
            self.assertEqual((os.readlink(root / "current"), os.readlink(root / "previous")), links)

    def test_check_changes_nothing(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            before = snapshot(root.parent)
            report = self.remote("check", manifest)["prune"]
            self.assertEqual(snapshot(root.parent), before)
            self.assertEqual((report["found"], report["would_prune"]), (6, sorted(OTHERS[:-1])))

    @needs_descriptor_delete
    def test_within_limit_is_a_no_op(self):
        for others in ((), OTHERS[:1]):
            with self.subTest(others=others), self.pi(*others) as (manifest, root, _health):
                before = snapshot(root)
                self.assertEqual(self.remote("apply", manifest)["prune"]["pruned"], [])
                self.assertEqual(snapshot(root), before)

    @needs_descriptor_delete
    def test_missing_previous_leaves_room_for_two_others(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            (root / "previous").unlink()
            (root / "releases" / OLD_PREVIOUS).rmdir()
            survivors = self.contents(root, [manifest["release"], *OTHERS[-2:]])
            preview = self.remote("check", manifest)["prune"]
            report = self.remote("apply", manifest)["prune"]
            self.assertEqual(self.contents(root), survivors)
            self.assertFalse(os.path.lexists(root / "previous"))
            self.assertEqual(report["pruned"], sorted(OTHERS[:-2]))
            self.assertEqual(preview["would_prune"], report["pruned"])

    @needs_descriptor_delete
    def test_first_deployment_has_nothing_to_prune(self):
        with self.pi() as (_manifest, root, _health):
            shutil.rmtree(root)
            deploy.UNIT_PATH.unlink()
            changed, archive = self.new_release(root)
            preview = self.remote("check", changed)["prune"]
            self.assertEqual((preview["found"], preview["would_prune"], preview["would_keep"]),
                             (0, [], [changed["release"]]))
            self.assertFalse(root.exists())
            result = self.remote("apply", changed, archive)
            self.assertIsNone(result["previous"])
            self.assertEqual((result["prune"]["kept"], result["prune"]["pruned"]), ([changed["release"]], []))

    def test_malformed_links_are_refused_untouched(self):
        targets = {
            "outside": "../outside", "absolute": f"/releases/{OLD_PREVIOUS}", "short id": "releases/abc",
            "climbing": f"releases/../releases/{OLD_PREVIOUS}", "nested": f"releases/{OLD_PREVIOUS}/static",
            "other folder": f"saved/{OLD_PREVIOUS}", "empty id": "releases/",
            "missing": "releases/" + "0" * 24, "regular file": None,
        }
        for link in ("current", "previous"):
            for label, target in targets.items():
                with self.subTest(link, target=label), self.pi(*OTHERS) as (manifest, root, _health):
                    (root / link).unlink()
                    (root / link).write_text("x") if target is None else (root / link).symlink_to(target)
                    deploy.DEPLOY_LOCK.touch()
                    before = snapshot(root.parent)
                    for mode in ("check", "apply"):
                        with self.assertRaisesRegex(ValueError, "refusing|target is missing"):
                            self.remote(mode, manifest)
                    self.assertEqual(snapshot(root.parent), before)

    @needs_descriptor_delete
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
            survivors = self.contents(root, [*strangers, OTHERS[-1], OLD_PREVIOUS, manifest["release"]])
            before = snapshot(outside)
            report = self.remote("apply", manifest)["prune"]
            self.assertEqual(set(report["unrecognised"]), strangers)
            self.assertEqual(len(strangers), 6)
            self.assertEqual(self.contents(root), survivors)
            self.assertEqual(snapshot(outside), before)
            self.assertEqual(report["pruned"], sorted(OTHERS[:-1]))

    @needs_descriptor_delete
    def test_symlink_inside_a_pruned_release_is_not_followed(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            outside = root.parent / "outside"
            outside.mkdir()
            (outside / "keep.txt").write_text("keep\n")
            oldest = root / "releases" / OTHERS[0]
            (oldest / "link").symlink_to(outside)
            os.utime(oldest, (1, 1))
            before = snapshot(outside)
            self.assertIn(OTHERS[0], self.remote("apply", manifest)["prune"]["pruned"])
            self.assertEqual(snapshot(outside), before)

    @needs_descriptor_delete
    def test_interrupted_prune_is_finished_by_the_next_deploy(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            survivors = self.contents(root, [manifest["release"], OLD_PREVIOUS, OTHERS[-1]])
            with mock.patch("shutil.rmtree", side_effect=OSError("card error")):
                report = self.remote("apply", manifest)["prune"]
            self.assertEqual(sorted(report["failed"]), sorted(OTHERS[:-1]))
            self.assertEqual(report["pruned"], [])
            self.assertFalse(self.names(root) & set(OTHERS[:-1]))
            self.remote("apply", manifest)
            self.assertEqual(self.contents(root), survivors)

    def test_redirected_layout_is_refused_untouched(self):
        def redirect(path, root):
            path.rename(root.parent / "saved")
            path.symlink_to(root.parent / "saved")

        def through_ancestor(root):
            alias = root.parent / "alias"
            alias.symlink_to(root.parent)
            paths = {name: alias / getattr(deploy, name).relative_to(root.parent)
                     for name in ("ROOT", "RELEASES", "CURRENT", "PREVIOUS", "OWNER_MARKER")}
            patched = mock.patch.multiple(deploy, **paths)
            patched.start()
            self.addCleanup(patched.stop)

        tampers = {
            "root": lambda root: redirect(root, root),
            "releases": lambda root: redirect(root / "releases", root),
            "current release": lambda root: redirect(root / os.readlink(root / "current"), root),
            "ancestor": through_ancestor,
        }
        for label, tamper in tampers.items():
            for mode in ("check", "apply"):
                with self.subTest(label, mode=mode), self.pi(*OTHERS) as (manifest, root, _health):
                    tamper(root)
                    deploy.DEPLOY_LOCK.touch()
                    before = snapshot(root.parent)
                    with self.assertRaisesRegex(ValueError, "refusing symlinked"):
                        self.remote(mode, manifest)
                    self.assertEqual(snapshot(root.parent), before)
                    self.doCleanups()

    def saved_deployment(self, root):
        """Copy the deployment aside, as a target an attacker could redirect to."""
        saved = root.parent / "saved"
        shutil.copytree(root, saved, symlinks=True)
        return saved

    @needs_descriptor_delete
    def test_root_redirected_after_the_deploy_is_not_pruned(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            saved = self.saved_deployment(root)
            before, apply = snapshot(saved), deploy.apply_release

            def apply_then_redirect(verified):
                result = apply(verified)
                root.rename(root.parent / "moved")
                root.symlink_to(saved)
                return result

            with mock.patch.object(deploy, "apply_release", apply_then_redirect):
                result = self.remote("apply", manifest)
            self.assertEqual(snapshot(saved), before)
            self.assertIn("refusing symlinked", result["prune"]["error"])
            self.assertEqual(result["current"], f"releases/{manifest['release']}")

    @needs_descriptor_delete
    def test_releases_swapped_during_the_prune_cannot_redirect_it(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            saved = self.saved_deployment(root)
            before, scan = snapshot(saved), deploy.scan_releases

            def scan_then_swap(*args):
                found = scan(*args)
                (root / "releases").rename(root / "moved")
                (root / "releases").symlink_to(saved / "releases")
                return found

            with mock.patch.object(deploy, "scan_releases", scan_then_swap):
                report = self.remote("apply", manifest)["prune"]
            self.assertEqual(snapshot(saved), before)
            # The validated directory is pruned wherever it was moved to.
            self.assertEqual(report["pruned"], sorted(OTHERS[:-1]))
            self.assertEqual({path.name for path in (root / "moved").iterdir()},
                             {manifest["release"], OLD_PREVIOUS, OTHERS[-1]})

    @needs_descriptor_delete
    def test_prune_requires_current_to_be_the_verified_release(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            apply = deploy.apply_release

            def apply_then_relink(verified):
                result = apply(verified)
                deploy.replace_link(root / "current", f"releases/{OTHERS[0]}")
                return result

            before = snapshot(root / "releases")
            with mock.patch.object(deploy, "apply_release", apply_then_relink):
                report = self.remote("apply", manifest)["prune"]
            self.assertIn("not the release just verified", report["error"])
            self.assertEqual(snapshot(root / "releases"), before)

    def test_python_without_descriptor_deletes_does_not_prune(self):
        with self.pi(*OTHERS) as (manifest, root, _health), mock.patch.object(deploy, "CAN_PRUNE", False):
            before = snapshot(root)
            self.assertIn("cannot delete", self.remote("apply", manifest)["prune"]["error"])
            self.assertEqual(snapshot(root), before)

    def test_reuse_target_must_be_a_real_directory(self):
        def external(release, changed, archive):
            outside = release.parents[2] / "outside"
            deploy.extract_release(io.BytesIO(archive), changed, outside)
            os.utime(outside, (1, 1))
            release.symlink_to(outside)

        def dangling(release, _changed, _archive):
            release.symlink_to(release.parents[2] / "absent")

        def regular_file(release, _changed, _archive):
            release.write_text("not a release\n")

        for plant in (external, dangling, regular_file):
            for mode in ("check", "apply"):
                with self.subTest(plant.__name__, mode=mode), self.pi(*OTHERS) as (_manifest, root, _health):
                    changed, archive = self.new_release(root)
                    plant(root / "releases" / changed["release"], changed, archive)
                    deploy.DEPLOY_LOCK.touch()
                    before = snapshot(root.parent)
                    with self.assertRaisesRegex(ValueError, "refusing symlinked"):
                        self.remote(mode, changed, archive)
                    self.assertEqual(snapshot(root.parent), before)

    def test_reuse_target_replaced_after_inspection_is_not_touched(self):
        with self.pi(*OTHERS) as (_manifest, root, _health):
            changed, archive = self.new_release(root)
            outside, inspect = root.parent / "outside", deploy.inspect_remote
            deploy.extract_release(io.BytesIO(archive), changed, outside)
            os.utime(outside, (1, 1))
            before = snapshot(outside)

            def inspect_then_plant(manifest):
                state = inspect(manifest)
                (root / "releases" / changed["release"]).symlink_to(outside)
                return state

            links = os.readlink(root / "current"), os.readlink(root / "previous")
            with mock.patch.object(deploy, "inspect_remote", inspect_then_plant), \
                    self.assertRaisesRegex(ValueError, "refusing symlinked"):
                self.remote("apply", changed, archive)
            self.assertEqual(snapshot(outside), before)
            self.assertEqual((os.readlink(root / "current"), os.readlink(root / "previous")), links)

    def test_concurrent_deployment_is_refused(self):
        with self.pi(*OTHERS) as (manifest, root, _health):
            before = snapshot(root)
            with deploy.deployment_lock(), self.assertRaisesRegex(RuntimeError, "another deployment"):
                self.remote("apply", manifest)
            self.assertEqual(snapshot(root), before)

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
