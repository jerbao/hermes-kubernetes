import hashlib
import io
import json
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

from hermes_kubernetes.operations.protocol import Client, OperationError
from hermes_kubernetes.operations.server import Runtime, Server
from hermes_kubernetes.operations.tasks import TASKS, received
from hermes_kubernetes.project.files import layout
from hermes_kubernetes.source.prepare import project_revision
from hermes_kubernetes.source.upstream import inputs_digest
from hermes_kubernetes.state.skills import distribution_digest
from hermes_kubernetes.state.versioning import capture
from hermes_kubernetes.terminal.versioning import PendingRuntime, SocketRuntime

ROOT = Path(__file__).resolve().parents[2]
# Captured with SocketRuntime.run("capture") at d25ffff (python -c path) on a home holding only config.yaml.
GOLDEN = ROOT / "tests/operations/golden/versioning_capture_d25ffff.json"


class ServerCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name).resolve()
        self.home = self.base / "state"
        self.home.mkdir()
        (self.home / "config.yaml").write_text("{}\n")
        self.source = self.base / "source"
        self.source.mkdir()
        self.server = Server(
            self.base / "socket", Runtime(self.home, self.source, self.base, {"name": "fixture"})
        )
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.client = Client(self.base / "socket")

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.temporary.cleanup()


class NamedTaskTests(ServerCase):
    def failure(self, name, payload):
        stderr = io.BytesIO()
        with self.assertRaisesRegex(OperationError, "task-failed: " + name):
            self.client.task(name, payload, stderr=stderr)
        return stderr.getvalue().decode()

    def fixture(self, kind="versioning", body=None):
        name = kind + "-acceptance-" + uuid.uuid4().hex
        relative = "skills/" + name + "/SKILL.md"
        path = self.home / relative
        path.parent.mkdir(parents=True)
        path.write_text(name if body is None else body)
        return relative, path

    def test_unknown_names_never_reach_a_module_attribute(self):
        for name in ("nope", "inside", "main", "os", "__import__", "../tasks", ""):
            with self.assertRaisesRegex(OperationError, "^unknown-task$"):
                self.client.task(name, {})

    def test_payload_must_be_a_json_object(self):
        for payload in ([], "x", 3, None):
            with self.assertRaisesRegex(OperationError, "^invalid-task-payload$"):
                self.client.task("env-inventory", payload)

    def test_capture_matches_in_process_capture(self):
        self.assertEqual(
            self.client.task("versioning-capture", {"known": {}}),
            capture(self.home, known={}),
        )

    def test_mkdir_refuses_symlinked_parent_and_creates_nothing(self):
        outside = self.base / "outside"
        outside.mkdir()
        (self.home / "link").symlink_to(outside)
        self.assertIn("symlink-in-path", self.failure("fixture-mkdir", {"path": "link/made"}))
        self.assertEqual(list(outside.iterdir()), [])
        self.assertIn("path-outside-home", self.failure("fixture-mkdir", {"path": "../made"}))
        self.assertFalse((self.base / "made").exists())
        self.assertEqual(self.client.task("fixture-mkdir", {"path": "a/b"}), {"created": True})
        self.assertTrue((self.home / "a/b").is_dir())

    def test_remove_refuses_paths_that_are_not_owned_fixtures(self):
        relative, path = self.fixture()
        keep = self.home / "skills/precious/SKILL.md"
        keep.parent.mkdir(parents=True)
        keep.write_text("precious")
        for bad in (
            "skills/precious/SKILL.md",
            relative.replace("SKILL.md", "OTHER.md"),
            "skills/other-acceptance-" + "0" * 32 + "/SKILL.md",
            "skills/versioning-acceptance-" + "0" * 31 + "/SKILL.md",
            "../" + relative,
            str(path),
        ):
            self.assertIn("not-an-owned-fixture", self.failure("fixture-remove", {"path": bad}))
        self.assertTrue(keep.exists() and path.exists())

    def test_remove_checks_sha256_and_removes_on_match(self):
        for kind in ("versioning", "timer"):
            relative, path = self.fixture(kind)
            wrong = hashlib.sha256(b"other").hexdigest()
            self.assertIn(
                "fixture-changed",
                self.failure("fixture-remove", {"path": relative, "sha256": wrong}),
            )
            self.assertTrue(path.exists())
            right = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(
                self.client.task("fixture-remove", {"path": relative, "sha256": right}),
                {"removed": True},
            )
            self.assertFalse(path.parent.exists())

    def test_remove_refuses_content_that_is_not_the_fixture(self):
        relative, path = self.fixture(body="someone else's skill")
        self.assertIn("fixture-changed", self.failure("fixture-remove", {"path": relative}))
        self.assertTrue(path.exists())

    def test_request_must_be_a_private_request_file(self):
        for bad in (
            "config.yaml",
            "state/versioning/request-" + "0" * 31 + ".tmp",
            "state/versioning/request-" + "g" * 32 + ".tmp",
            "state/versioning/../../config.yaml",
            "state/versioning/request-" + "0" * 32 + ".json",
            "state/versioning/request-" + "0" * 32 + ".tmp.extra",
        ):
            self.assertIn(
                "invalid-request-path", self.failure("versioning-capture", {"request": bad})
            )
        self.assertEqual((self.home / "config.yaml").read_text(), "{}\n")

    def test_request_file_is_read_then_deleted(self):
        (self.home / "state/versioning").mkdir(parents=True)
        name = "state/versioning/request-" + uuid.uuid4().hex + ".tmp"
        (self.home / name).write_text('{"a": 1}')
        self.assertEqual(received(self.home, {"request": name}, "known"), {"a": 1})
        self.assertFalse((self.home / name).exists())
        (self.home / name).write_text("not json")
        with self.assertRaises(ValueError):
            received(self.home, {"request": name}, "known")
        self.assertFalse((self.home / name).exists())
        self.assertEqual(received(self.home, {"known": {"b": 2}}, "known"), {"b": 2})

    def test_request_refuses_symlinked_directory(self):
        outside = self.base / "outside"
        outside.mkdir()
        name = "request-" + uuid.uuid4().hex + ".tmp"
        (outside / name).write_text("{}")
        (self.home / "state").mkdir()
        (self.home / "state/versioning").symlink_to(outside)
        self.assertIn(
            "symlink-in-path",
            self.failure("versioning-capture", {"request": "state/versioning/" + name}),
        )
        self.assertTrue((outside / name).exists())

    def test_every_task_name_is_registered_once(self):
        self.assertEqual(
            sorted(TASKS),
            [
                "env-inventory",
                "fixture-mkdir",
                "fixture-remove",
                "native-lock",
                "pm-restore",
                "versioning-apply",
                "versioning-capture",
            ],
        )


class SocketRuntimeTests(ServerCase):
    def provenance(self, **override):
        value = {
            "source_inputs_sha256": inputs_digest(ROOT),
            "distribution_skills_sha256": distribution_digest(
                ROOT / "skills", layout(ROOT)["skills"]
            ),
            "project_revision": project_revision(ROOT),
        }
        (self.home / "state").mkdir(exist_ok=True)
        (self.home / "state/hermes-provenance.json").write_text(json.dumps({**value, **override}))

    def runtime(self):
        return SocketRuntime(self.base / "project", self.base / "socket", bundle=ROOT)

    def test_run_capture_equals_golden_from_python_c_era_and_leaves_no_request(self):
        self.assertEqual(self.runtime().run("capture"), json.loads(GOLDEN.read_text()))
        self.assertEqual(list((self.home / "state/versioning").glob("request-*.tmp")), [])

    def test_capture_refuses_a_different_project_revision(self):
        self.provenance()
        self.assertEqual(self.runtime().capture(), capture(self.home, known={}))
        self.provenance(project_revision="f" * 40)
        with self.assertRaises(PendingRuntime):
            self.runtime().capture()


if __name__ == "__main__":
    unittest.main()
