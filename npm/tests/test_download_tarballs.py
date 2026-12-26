#!/usr/bin/env python3
"""Tests for download-tarballs.js and upload-tarballs.py, using real npm against local-only registries.

Run: python3 -B -m unittest discover -s npm/tests -p 'test_download_tarballs.py' -v

These carry over the cases from the deprecated downloaders' tests that make
sense for a script that reads a finished lockfile.

Not carried over, because the script has no such feature: package-list parsing,
version/tag/engines resolution, resume state files, the shared source cache,
transfer TAR creation, and rewritten lockfiles. Updating an existing download
(the deprecated --update cases) is left for a separate change.
"""

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

from test_npm_http_bundle import SourceRegistry, integrity
from test_npm_lock_workflow import Registry as PublishRegistry
from test_upload_npm_artifactory_bundle import FixtureRegistry, archive_metadata


NPM_DIR = Path(__file__).resolve().parents[1]
DOWNLOADER = NPM_DIR / "download-tarballs.js"
UPLOADER = NPM_DIR / "upload-npm-artifactory-bundle.py"
NODE = shutil.which("node")
NPM = shutil.which("npm")
POSIX = os.name == "posix"


@unittest.skipUnless(NODE and NPM, "Requires Node and npm")
class DownloadTarballsCase(unittest.TestCase):
    def setUp(self):
        # Spaces in every path exercise the quoting of the npm command.
        temp = tempfile.TemporaryDirectory(prefix="npm download tarballs ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.lock = self.project / "package-lock.json"
        self.out = self.root / "tarballs out"
        self.marker = self.root / "hook-ran"
        self.source = SourceRegistry()
        self.addCleanup(self.source.close)
        self.userconfig = self.root / "user.npmrc"
        self.userconfig.write_text("registry=" + self.source.url + "\n")
        self.env = {key: value for key, value in os.environ.items()
                    if not key.lower().startswith("npm_config_")
                    and key.lower() not in ("npm_token", "node_options", "node_path",
                                            "http_proxy", "https_proxy", "all_proxy")}
        self.env.update({
            "npm_config_userconfig": str(self.userconfig),
            "npm_config_globalconfig": str(self.root / "no-global.npmrc"),
            "npm_config_cache": str(self.root / "npm cache"),
            "npm_config_fetch_retries": "0",
            "npm_config_update_notifier": "false",
        })

    def add(self, name, version="1.0.0", metadata=None, **options):
        """Publish a fixture and return its lockfile entry."""
        manifest = self.source.add(name, version, metadata, **options)
        entry = {"version": version, "resolved": manifest["dist"]["tarball"],
                 "integrity": manifest["dist"]["integrity"]}
        for field in ("os", "cpu", "libc", "engines"):
            if field in manifest:
                entry[field] = manifest[field]
        return entry

    def write_lock(self, packages, **extra):
        self.lock.write_text(json.dumps({
            "name": "fixture", "version": "1.0.0", "lockfileVersion": 3,
            "packages": {"": {"name": "fixture", "version": "1.0.0"},
                         **{"node_modules/" + key: value for key, value in packages.items()}},
            **extra}))

    def run_script(self, *args, success=True, script=DOWNLOADER, cwd=None, env=None):
        args = args or ("--lock", str(self.lock), "--out", str(self.out))
        result = subprocess.run([NODE, str(script), *args], cwd=cwd or self.root,
                                env=env or self.env, capture_output=True, text=True, timeout=120)
        diagnostic = result.stdout + "\n" + result.stderr
        if success:
            self.assertEqual(result.returncode, 0, diagnostic)
            self.assertIn("Done.", result.stdout)
        else:
            self.assertNotEqual(result.returncode, 0, diagnostic)
            self.assertNotIn("Done.", result.stdout)
        self.assertFalse(self.marker.exists(), "No package lifecycle hook may execute")
        return result

    def upload(self, *args, success=True):
        result = subprocess.run([
            sys.executable, "-B", str(UPLOADER), "--packages-dir", str(self.out),
            "--sanitize-scripts", "--work-dir", str(self.root / "upload"), *args,
        ], cwd=self.root, env=self.env, capture_output=True, text=True, timeout=120)
        (self.assertEqual if success else self.assertNotEqual)(
            result.returncode, 0, result.stdout + "\n" + result.stderr)
        return result

    def files(self):
        return {file.name for file in self.out.glob("*.tgz")} if self.out.exists() else set()

    def identities(self):
        found = set()
        for file in self.out.glob("*.tgz"):
            package = archive_metadata(file.read_bytes())
            found.add(package["name"] + "@" + package["version"])
        return found

    def listed(self, name="package-list.txt"):
        return [line for line in (self.project / name).read_text().split("\n") if line]

    def blob(self, entry):
        return self.source.blobs[unquote(urlsplit(entry["resolved"]).path)]

    def tarball_requests(self, entry=None):
        route = unquote(urlsplit(entry["resolved"]).path) if entry else None
        return sum(item["path"] == route if route else item["path"].endswith(".tgz")
                   for item in self.source.requests)


class LockfileSelectionTests(DownloadTarballsCase):
    def test_nested_versions_aliases_and_scopes_are_downloaded_once(self):
        old, new = self.add("shared", "1.8.0"), self.add("shared", "2.0.9")
        self.write_lock({
            "shared": new, "left": self.add("left"), "left/node_modules/shared": old,
            "right": self.add("right"), "right/node_modules/shared": old,
            "alias": {**self.add("@fixture/leaf"), "name": "@fixture/leaf"},
        })
        self.run_script()
        expected = {"shared@1.8.0", "shared@2.0.9", "left@1.0.0", "right@1.0.0", "@fixture/leaf@1.0.0"}
        self.assertEqual(self.identities(), expected)
        self.assertEqual(self.listed(), sorted(expected))
        self.assertIn("fixture-leaf-1.0.0.tgz", self.files())
        self.assertEqual(self.tarball_requests(old), 1)
        self.assertEqual((self.out / "shared-1.8.0.tgz").read_bytes(), self.blob(old),
                         "Tarballs must be the registry's original bytes")

    def test_locked_version_is_used_when_latest_has_moved(self):
        locked = self.add("app", "1.0.0")
        self.add("app", "2.0.0")
        self.write_lock({"app": locked})
        self.run_script()
        self.assertEqual(self.identities(), {"app@1.0.0"})

    def test_dev_peer_and_optional_entries_are_included(self):
        self.write_lock({name: {**self.add(name + "-leaf"), "name": name + "-leaf", name: True}
                         for name in ("dev", "peer", "optional")})
        self.run_script()
        self.assertEqual(self.identities(), {"dev-leaf@1.0.0", "peer-leaf@1.0.0", "optional-leaf@1.0.0"})

    def test_other_platforms_are_skipped_and_listed(self):
        fields = {
            "windows-only": {"os": ["win32"]}, "arm-only": {"cpu": ["arm64"]},
            "musl-only": {"libc": ["musl"]}, "not-linux": {"os": ["!linux"]},
            "linux-x64": {"os": ["linux"], "cpu": ["x64"], "libc": ["glibc"]},
            "not-windows": {"os": ["!win32"]}, "any-cpu": {"cpu": ["any"]},
        }
        entries = {name: {**self.add(name, metadata=meta), "optional": True} for name, meta in fields.items()}
        # Older lockfiles omit libc, so the package name decides.
        entries["native-linux-x64-musl"] = self.add("native-linux-x64-musl")
        self.write_lock(entries)
        self.run_script()
        self.assertEqual(self.identities(), {"linux-x64@1.0.0", "not-windows@1.0.0", "any-cpu@1.0.0"})
        self.assertEqual(self.listed("skipped-list.txt"), [
            "arm-only@1.0.0", "musl-only@1.0.0", "native-linux-x64-musl@1.0.0",
            "not-linux@1.0.0", "windows-only@1.0.0"])
        self.assertFalse(any("windows-only" in item["path"] for item in self.source.requests))

    def test_edited_target_selects_that_platform(self):
        # The documented way to change platforms is to edit TARGET.
        text, count = re.subn(r"const TARGET = \{.*?\};",
                              "const TARGET = { os: 'linux', cpu: 'arm64', libc: 'musl' };",
                              DOWNLOADER.read_text())
        self.assertEqual(count, 1)
        script = self.root / "edited download.js"
        script.write_text(text)
        self.write_lock({
            "glibc-only": self.add("glibc-only", metadata={"os": ["linux"], "libc": ["glibc"]}),
            "arm-musl": self.add("arm-musl", metadata={"cpu": ["arm64"], "libc": ["musl"]}),
            "x64-only": self.add("x64-only", metadata={"cpu": ["x64"]}),
        })
        self.run_script(script=script)
        self.assertEqual(self.identities(), {"arm-musl@1.0.0"})

    def test_bundled_dependencies_stay_inside_their_parent(self):
        embedded = json.dumps({"name": "embedded", "version": "1.0.0"}).encode()
        parent = self.add("parent", metadata={"dependencies": {"embedded": "1.0.0"},
                                              "bundleDependencies": ["embedded"]},
                          extra_files={"package/node_modules/embedded/package.json": embedded})
        self.write_lock({"parent": parent,
                         "parent/node_modules/embedded": {"version": "1.0.0", "inBundle": True}})
        self.run_script()
        self.assertEqual(self.identities(), {"parent@1.0.0"})
        with tarfile.open(self.out / "parent-1.0.0.tgz") as archive:
            self.assertIn("package/node_modules/embedded/package.json", archive.getnames())

    def test_long_names_and_prereleases(self):
        name = "@fixture/" + "long-package-name-" * 10 + "end"
        self.assertLess(len(name), 214)
        self.write_lock({name: self.add(name), "beta": self.add("beta", "1.0.0-beta.1")})
        self.run_script()
        self.assertEqual(self.identities(), {name + "@1.0.0", "beta@1.0.0-beta.1"})
        requests = self.tarball_requests()
        self.run_script()
        self.assertEqual(self.tarball_requests(), requests, "Expected file names must match npm's")

    def test_lockfile_v2_is_read_and_v1_is_rejected(self):
        entry = self.add("app")
        self.write_lock({"app": entry}, lockfileVersion=2, dependencies={"app": entry})
        self.run_script()
        self.assertEqual(self.identities(), {"app@1.0.0"})
        self.lock.write_text(json.dumps({"lockfileVersion": 1, "dependencies": {"app": entry}}))
        result = self.run_script(success=False)
        self.assertIn('no "packages" section', result.stderr)

    def test_lockfile_is_unchanged_and_crlf_is_accepted(self):
        self.write_lock({"app": self.add("app")})
        raw = json.dumps(json.loads(self.lock.read_text()), indent=2).replace("\n", "\r\n").encode()
        self.lock.write_bytes(raw)
        self.run_script()
        self.assertEqual(self.lock.read_bytes(), raw)


class ArgumentTests(DownloadTarballsCase):
    def test_defaults_and_directory_lock_argument(self):
        self.write_lock({"app": self.add("app")})
        self.run_script("--lock", str(self.project), "--out", "relative out")
        self.assertTrue((self.root / "relative out" / "app-1.0.0.tgz").is_file())
        result = subprocess.run([NODE, str(DOWNLOADER)], cwd=self.project, env=self.env,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.project / "tarballs" / "app-1.0.0.tgz").is_file())

    def test_preflight_errors_create_nothing_and_make_no_requests(self):
        self.write_lock({"app": self.add("app")})
        lock, out = str(self.lock), str(self.out)
        broken = self.root / "broken.json"
        broken.write_text("{not json")
        for args, message in (
                (("--lock", str(self.root / "missing.json"), "--out", out), "Lockfile not found"),
                (("--out", out, "--lock"), "Missing value after --lock"),
                (("--lock", "--out", out), "Missing value after --lock"),
                (("--lock", lock, "--out"), "Missing value after --out"),
                (("--lock", str(broken), "--out", out), "JSON")):
            with self.subTest(args=args):
                self.assertIn(message, self.run_script(*args, success=False).stderr)
                self.assertFalse(self.out.exists())
        self.assertFalse(self.source.requests)


class DownloadTests(DownloadTarballsCase):
    def test_failed_run_keeps_progress_and_rerun_fetches_only_the_rest(self):
        marker = self.out / "npm-bundle.INCOMPLETE"
        # npm is called with 40 packages at a time; the 41st fails.
        entries = {"pkg-%02d" % index: self.add("pkg-%02d" % index) for index in range(40)}
        entries["missing"] = {"version": "1.0.0", "resolved": self.source.url + "missing/-/missing-1.0.0.tgz"}
        self.write_lock(entries)
        self.run_script(success=False)
        self.assertEqual(len(self.files()), 40)
        self.assertTrue(marker.is_file())
        self.add("missing")
        requests = self.tarball_requests()
        result = self.run_script()
        self.assertIn("1 still to download", result.stdout)
        self.assertEqual(self.tarball_requests(), requests + 1)
        self.assertEqual(len(self.identities()), 41)
        self.assertFalse(marker.exists())
        self.assertFalse((self.out / ".partial").exists())

    def test_missing_optional_package_is_fatal(self):
        self.write_lock({"missing": {"version": "1.0.0", "optional": True,
                                     "resolved": self.source.url + "missing/-/missing-1.0.0.tgz"}})
        self.run_script(success=False)

    def test_optional_authentication_failure_is_fatal(self):
        self.write_lock({"private-package": {**self.add("private-package"), "optional": True}})
        self.source.errors["/source/private-package"] = 401
        self.run_script(success=False)
        self.assertFalse(self.files())

    def test_tarball_not_matching_registry_integrity_is_rejected(self):
        entry = self.add("app")
        self.source.documents["app"]["versions"]["1.0.0"]["dist"]["integrity"] = integrity(b"different")
        self.write_lock({"app": entry})
        self.run_script(success=False)
        self.assertFalse(self.files())

    def test_configured_registry_is_used_instead_of_the_resolved_host(self):
        self.write_lock({"app": {**self.add("app"), "resolved": "https://registry.invalid/app/-/app-1.0.0.tgz"}})
        self.run_script()
        self.assertEqual(self.identities(), {"app@1.0.0"})

    def test_registry_token_is_sent_but_not_leaked_on_cross_host_redirect(self):
        external = SourceRegistry()
        self.addCleanup(external.close)
        entry = self.add("app")
        external.blobs["/cdn/app.tgz"] = self.blob(entry)
        # npm compares host names, so use a name that differs from 127.0.0.1.
        self.source.redirects[unquote(urlsplit(entry["resolved"]).path)] = (
            external.origin.replace("127.0.0.1", "localhost") + "/cdn/app.tgz")
        with self.userconfig.open("a") as config:
            config.write(self.source.url[len("http:"):] + ":_authToken=fixture-source-token\n")
        self.write_lock({"app": entry})
        self.run_script()
        self.assertEqual(self.source.requests[0]["authorization"], "Bearer fixture-source-token")
        self.assertTrue(external.requests)
        self.assertTrue(all(item["authorization"] is None for item in external.requests))


@unittest.skipUnless(POSIX, "Uses executable stand-ins for npm")
class LauncherTests(DownloadTarballsCase):
    def fake_npm(self, directory):
        directory.mkdir()
        log = directory / "calls.jsonl"
        npm = directory / "npm"
        npm.write_text("#!" + NODE + "\nrequire('fs').appendFileSync(" + json.dumps(str(log)) +
                       ", JSON.stringify({args: process.argv.slice(2), "
                       "strictSsl: process.env.npm_config_strict_ssl}) + '\\n');\n")
        npm.chmod(0o755)
        return log

    def test_first_npm_on_path_gets_exact_arguments_and_npm_settings(self):
        first = self.fake_npm(self.root / "first npm")
        second = self.fake_npm(self.root / "second npm")
        self.write_lock({"@fixture/leaf": self.add("@fixture/leaf")})
        # The stand-in saves nothing, which must be reported rather than ignored.
        result = self.run_script(success=False, env={**self.env, "npm_config_strict_ssl": "false", "PATH": os.pathsep.join(
            (str(first.parent), str(second.parent), "/usr/bin", "/bin"))})
        self.assertIn("was not created by npm pack", result.stderr)
        self.assertFalse(second.exists())
        [call] = [json.loads(line) for line in first.read_text().splitlines()]
        self.assertEqual(call["args"], ["pack", "@fixture/leaf@1.0.0", "--pack-destination",
                                        str(self.out / ".partial"), "--silent"])
        self.assertEqual(call["strictSsl"], "false")

    def test_missing_npm_fails(self):
        self.write_lock({"app": self.add("app")})
        empty = self.root / "empty path"
        empty.mkdir()
        self.run_script(success=False, env={**self.env, "PATH": str(empty)})


class UploaderHandoffTests(DownloadTarballsCase):
    def test_lifecycle_hooks_never_run_and_uploader_removes_them(self):
        hook = "node -e \"require('fs').writeFileSync(" + json.dumps(str(self.marker)).replace('"', "'") + ",'x')\""
        unsafe = {"scripts": {name: hook for name in ("prepack", "prepare", "postpack", "install", "postinstall")},
                  "private": True, "publishConfig": {"registry": "https://unreachable.invalid"}}
        embedded = json.dumps({"name": "embedded", "version": "1.0.0", **unsafe}).encode()
        self.write_lock({"app": self.add("app", metadata={**unsafe, "bundleDependencies": ["embedded"]},
                         extra_files={"package/node_modules/embedded/package.json": embedded})})
        self.run_script()
        self.assertIn("scripts", archive_metadata((self.out / "app-1.0.0.tgz").read_bytes()))
        self.upload("--registry-url", "https://unreachable.invalid/npm/", "--dry-run")
        self.assertFalse(self.marker.exists())
        [prepared] = (self.root / "upload" / "prepared-bundle").rglob("*.tgz")
        with tarfile.open(prepared) as archive:
            for name in ("package/package.json", "package/node_modules/embedded/package.json"):
                manifest = json.load(archive.extractfile(name))
                for field in ("scripts", "private", "publishConfig"):
                    self.assertNotIn(field, manifest)

    def test_archive_links_are_rejected_before_upload(self):
        record = tarfile.TarInfo("package/link")
        record.type = tarfile.SYMTYPE
        record.linkname = "index.js"
        self.write_lock({"app": self.add("app", extra_members=[(record, None)])})
        self.run_script()
        result = self.upload("--registry-url", "https://unreachable.invalid/npm/", "--dry-run", success=False)
        self.assertIn("link", (result.stdout + result.stderr).lower())

    def test_generated_lock_download_publish_install(self):
        self.add("fixture-leaf", "1.0.0")
        self.add("fixture-leaf", "2.0.0", extra_files={"package/index.js": b"module.exports = 2;\n"})
        self.add("fixture-other-platform", metadata={"os": ["win32"]})
        self.add("@fixture/parent", metadata={"dependencies": {"fixture-leaf": "1.0.0"},
                 "optionalDependencies": {"fixture-other-platform": "1.0.0"},
                 "scripts": {"postinstall": "exit 99"}})
        project = json.dumps({"name": "airgap-fixture", "version": "1.0.0", "private": True, "dependencies": {
            "fixture-leaf": "2.0.0", "aliased-parent": "npm:@fixture/parent@1.0.0"}})
        (self.project / "package.json").write_text(project)

        def npm(*args, cwd):
            result = subprocess.run([NPM, *args, "--ignore-scripts", "--no-audit", "--no-fund"],
                                    cwd=cwd, env=self.env, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)

        npm("install", "--package-lock-only", cwd=self.project)
        self.run_script()
        self.assertEqual(self.identities(), {"fixture-leaf@1.0.0", "fixture-leaf@2.0.0", "@fixture/parent@1.0.0"})
        self.assertEqual(self.listed("skipped-list.txt"), ["fixture-other-platform@1.0.0"])

        self.source.disabled = True
        requests = len(self.source.requests)
        server = ThreadingHTTPServer(("127.0.0.1", 0), PublishRegistry)
        server.packuments, server.blobs, server.requests, server.source_disabled = {}, {}, [], True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        target = "http://127.0.0.1:" + str(server.server_port) + "/target/"
        self.upload("--registry-url", target, "--allow-http")
        self.assertEqual(server.packuments[("target", "fixture-leaf")]["dist-tags"]["latest"], "2.0.0")

        consumer = self.root / "consumer"
        consumer.mkdir()
        (consumer / "package.json").write_text(project)
        npm("install", "--registry", target, "--cache", str(self.root / "fresh cache"), cwd=consumer)
        values = subprocess.check_output([NODE, "-p", "[require('fixture-leaf'), "
            "require('aliased-parent/node_modules/fixture-leaf')].join()"], cwd=consumer, text=True)
        self.assertEqual(values.strip(), "2,42")
        self.assertEqual(len(self.source.requests), requests, "The airgapped side must not contact the source")


class VerificationTests(DownloadTarballsCase):
    def assert_rejected(self, message):
        result = self.run_script(success=False)
        self.assertIn(message, result.stderr)
        self.assertNotIn("app-1.0.0.tgz", self.files())

    def test_tarball_not_matching_lockfile_integrity_is_rejected(self):
        self.write_lock({"app": {**self.add("app"), "integrity": integrity(b"different")},
                         "good": self.add("good")})
        self.assert_rejected("app@1.0.0: tarball does not match the integrity")
        self.assertIn("good-1.0.0.tgz", self.files(), "Verified packages are kept for the next run")

    def test_conflicting_integrity_for_one_version_is_rejected(self):
        entry = self.add("app")
        self.write_lock({"app": entry, "other": self.add("other"),
                         "other/node_modules/app": {**entry, "integrity": integrity(b"different")}})
        self.assert_rejected("conflicting integrity")
        self.assertFalse(self.source.requests)

    def test_sha1_and_missing_integrity_are_accepted(self):
        old, bare = self.add("old"), self.add("bare")
        old["integrity"] = "sha1-" + base64.b64encode(hashlib.sha1(self.blob(old)).digest()).decode()
        del bare["integrity"]
        self.write_lock({"old": old, "bare": bare})
        self.run_script()
        self.assertEqual(self.identities(), {"old@1.0.0", "bare@1.0.0"})

    def test_tarball_identity_must_match_the_locked_package(self):
        self.write_lock({"app": self.add("app", archive_metadata_override={"name": "wrong", "version": "1.0.0"})})
        self.assert_rejected("app@1.0.0: tarball contains wrong@1.0.0")

    def test_scoped_and_unscoped_file_names_do_not_collide(self):
        self.write_lock({"@a/b": self.add("@a/b"), "a-b": self.add("a-b")})
        self.run_script()
        self.assertEqual(self.identities(), {"@a/b@1.0.0", "a-b@1.0.0"})
        self.assertEqual(archive_metadata((self.out / "a-b-1.0.0.tgz").read_bytes())["name"], "a-b")
        requests = self.tarball_requests()
        self.run_script()
        self.assertEqual(self.tarball_requests(), requests)

    def test_damaged_existing_tarball_is_downloaded_again(self):
        entry = self.add("app")
        for with_integrity in (True, False):
            with self.subTest(with_integrity=with_integrity):
                if not with_integrity:
                    del entry["integrity"]
                self.write_lock({"app": entry})
                self.out.mkdir(exist_ok=True)
                (self.out / "app-1.0.0.tgz").write_bytes(self.blob(entry)[:60])
                self.run_script()
                self.assertEqual((self.out / "app-1.0.0.tgz").read_bytes(), self.blob(entry))

    def test_git_and_file_dependencies_are_reported(self):
        self.write_lock({"app": self.add("app"),
                         "from-git": {"version": "1.0.0", "resolved": "git+https://example.invalid/repo.git#abc"},
                         "from-file": {"version": "1.0.0", "resolved": "file:../package.tgz"}})
        result = self.run_script()
        for spec in ("from-git@1.0.0", "from-file@1.0.0"):
            self.assertIn(spec, result.stderr)
            self.assertIn(spec + " (git or file dependency)", self.listed("skipped-list.txt"))
        self.assertEqual(self.identities(), {"app@1.0.0"})

    def test_workspaces_and_links_are_left_out(self):
        self.write_lock({"app": self.add("app"), "local": {"resolved": "packages/local", "link": True}})
        lock = json.loads(self.lock.read_text())
        lock["packages"]["packages/local"] = {"name": "local", "version": "1.0.0"}
        self.lock.write_text(json.dumps(lock))
        self.run_script()
        self.assertEqual(self.listed(), ["app@1.0.0"])

    def test_entry_without_resolved_url_is_downloaded(self):
        entry = self.add("app")
        del entry["resolved"]
        self.write_lock({"app": entry})
        self.run_script()
        self.assertEqual(self.identities(), {"app@1.0.0"})

    def test_utf8_bom_lockfile_is_accepted(self):
        self.write_lock({"app": self.add("app")})
        self.lock.write_bytes(b"\xef\xbb\xbf" + self.lock.read_bytes())
        self.run_script()


class UploadScriptTests(DownloadTarballsCase):
    def setUp(self):
        super().setUp()
        self.target = FixtureRegistry()
        self.addCleanup(self.target.close)

    def upload_script(self, *args, success=True):
        result = subprocess.run([
            sys.executable, "-B", str(NPM_DIR / "upload-tarballs.py"), "--dir", str(self.out),
            "--registry-url", self.target.url, "--allow-http", "--work-dir",
            tempfile.mkdtemp(dir=self.root), *args,
        ], cwd=self.root, env={**self.env, "ARTIFACTORY_TOKEN": "fixture-token"},
            capture_output=True, text=True, timeout=120)
        (self.assertEqual if success else self.assertNotEqual)(
            result.returncode, 0, result.stdout + "\n" + result.stderr)
        return result

    def test_each_package_is_uploaded_once_without_scripts(self):
        self.write_lock({
            "app": self.add("app", metadata={"scripts": {"postinstall": "exit 99"}, "private": True}),
            "@a/b": self.add("@a/b"), "a-b": self.add("a-b"),
        })
        self.run_script()
        self.upload_script("--dry-run")
        self.assertFalse(self.target.requests)
        self.upload_script()
        self.assertEqual({name for request in self.target.puts for name in [request["payload"]["name"]]},
                         {"app", "@a/b", "a-b"})
        self.assertEqual(len(self.target.puts), 3)
        self.assertTrue(all(request["authorization"] == "Bearer fixture-token" for request in self.target.puts))
        self.assertNotIn("scripts", self.target.documents["app"]["versions"]["1.0.0"])

    def test_package_with_another_top_level_folder_is_uploaded(self):
        # @types/* tarballs use "node/", "estree/", and so on.
        entry = self.add("@types/node", metadata={"scripts": {"postinstall": "exit 99"}})
        renamed = io.BytesIO()
        with tarfile.open(fileobj=io.BytesIO(self.blob(entry))) as old, \
                tarfile.open(fileobj=renamed, mode="w:gz") as new:
            for member in old.getmembers():
                content = old.extractfile(member)
                member.name = member.name.replace("package/", "node/", 1)
                new.addfile(member, content)
        data = renamed.getvalue()
        self.source.blobs[unquote(urlsplit(entry["resolved"]).path)] = data
        dist = self.source.documents["@types/node"]["versions"]["1.0.0"]["dist"]
        dist.update(integrity=integrity(data), shasum=hashlib.sha1(data).hexdigest())
        self.write_lock({"@types/node": {**entry, "integrity": integrity(data)}})
        self.run_script()
        self.upload_script()
        self.assertNotIn("scripts", self.target.documents["@types/node"]["versions"]["1.0.0"])

    def test_incomplete_missing_or_damaged_downloads_are_refused(self):
        self.write_lock({"app": self.add("app"), "other": self.add("other")})
        self.source.errors["/source/other"] = 404
        self.run_script(success=False)
        self.assertIn("Incomplete", self.upload_script(success=False).stderr)
        self.source.errors.clear()
        self.run_script()
        tarball = self.out / "app-1.0.0.tgz"
        data = tarball.read_bytes()
        tarball.unlink()
        self.assertIn("Missing", self.upload_script(success=False).stderr)
        tarball.write_bytes(data[:-1])
        self.assertIn("mismatch", self.upload_script(success=False).stderr)
        self.assertFalse(self.target.requests)

    def test_only_packages_from_the_latest_lockfile_run_are_uploaded(self):
        self.write_lock({"app": self.add("app")})
        self.run_script()
        shutil.copy(self.out / "app-1.0.0.tgz", self.out / "leftover-1.0.0.tgz")
        self.upload_script()
        self.assertEqual(len(self.target.puts), 1)


if __name__ == "__main__":
    unittest.main()
