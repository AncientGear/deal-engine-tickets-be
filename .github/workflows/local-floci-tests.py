"""Offline checks for the local lab; requires the existing CI dependency PyYAML.

The lab has no self-hosted runner (decision L17): the delivery runs as
`scripts/local-lab/deliver.sh` on the developer machine, and GitHub only runs
`promote-local.yml`. The script tests stub docker, kubectl, aws, go and curl on
PATH, so they never touch a real cluster, registry, database or AWS account.
"""
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from datetime import datetime, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
DELIVER = REPO / "scripts/local-lab/deliver.sh"
PROMOTE = yaml.safe_load((ROOT / "promote-local.yml").read_text())
PROMOTE_TEXT = (ROOT / "promote-local.yml").read_text()
REGISTRY = "000000000000.dkr.ecr.us-east-2.localhost:4566"
IMAGE_REPOSITORY = f"{REGISTRY}/deal-engine/backend"
NODES = ("desktop-control-plane", "desktop-worker", "desktop-worker2",
         "desktop-worker3")
TAG_PATTERN = r"^[1-9][0-9]*-[1-9][0-9]*$"
DELETED_WORKFLOWS = ("local-delivery-amd64.yml", "local-delivery.yml",
                     "publish-floci.yml")
# Byte-identical to origin/dev. Changing an AWS workflow must update its digest
# here, which makes the change explicit in review.
AWS_WORKFLOWS = {
    "ci.yml": "2a89aef705888c1fc4339ef2e6a61f2f845"
              "466c850fb674c7057eadaf564a42c",
    "publish-ecr.yml": "6159b4feaaaafa679248500123b73ba4a"
                       "9209c749e6c141fbde25e1267144b68",
    "gitops-access-check.yml": "175a25d6486e7b340e225e7773e05c1e"
                               "998846763069ce2b9ccf8889f212c9c6",
}
LOCAL_MARKERS = ("floci", "FLOCI", "docker-desktop", "local-delivery",
                 "ctr --namespace")

DOCKER_STUB = """#!/usr/bin/env python3
import os, sys

args = sys.argv[1:]
log = os.environ["STUB_LOG"]
with open(log, "a", encoding="utf-8") as handle:
    handle.write("docker " + " ".join(args) + "\\n")
if not args:
    sys.exit(9)
verb = args[0]
if verb == "exec":
    if "import" in args:
        sys.stdin.buffer.read()
        sys.exit(0)
    if "ls" in args and "images" in args:
        override = os.environ.get("STUB_NODE_IMAGES")
        if override is not None:
            print(override.replace(",", "\\n"))
            sys.exit(0)
        with open(log, encoding="utf-8") as handle:
            tagged = [line.split()[-1] for line in handle
                      if line.startswith("docker tag ")]
        try:
            print("\\n".join(tagged[-1:]), flush=True)
            # Real ctr keeps writing after the match; a reader that stops
            # early makes it die of SIGPIPE.
            for index in range(int(os.environ.get("STUB_LS_PADDING", "0"))):
                print(f"docker.io/library/filler:{index}", flush=True)
        except BrokenPipeError:
            sys.exit(141)
        sys.exit(0)
    sys.exit(0)
if verb == "save":
    index = args.index("--output") if "--output" in args else args.index("-o")
    with open(args[index + 1], "wb") as handle:
        handle.write(b"archive")
    sys.exit(0)
if args[:2] == ["image", "inspect"]:
    fmt = args[args.index("--format") + 1] if "--format" in args else ""
    print("linux/amd64" if "Architecture" in fmt else "")
    sys.exit(0)
if verb == "run":
    print("stub-container")
    sys.exit(0)
if verb == "login":
    sys.stdin.read()
    sys.exit(0)
if verb == "logs":
    print("stub logs")
    sys.exit(0)
if verb in ("build", "tag", "push", "stop", "rm", "logout", "network"):
    sys.exit(0)
sys.exit(9)
"""

KUBECTL_STUB = """#!/usr/bin/env python3
import os, sys

args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as handle:
    handle.write("kubectl " + " ".join(args) + "\\n")
if "get" in args and "nodes" in args:
    for name in %r[:int(os.environ.get("STUB_NODE_COUNT", "4"))]:
        print(name)
    sys.exit(0)
sys.exit(9)
""" % (NODES,)

AWS_STUB = """#!/usr/bin/env python3
import os, sys

args = sys.argv[1:]
log = os.environ["STUB_LOG"]
with open(log, "a", encoding="utf-8") as handle:
    handle.write("aws " + " ".join(args) + "\\n")
down = bool(os.environ.get("STUB_AWS_DOWN"))
if down:
    print("An error occurred (ConnectionError)", file=sys.stderr)
    sys.exit(255)
if "describe-repositories" in args:
    print(os.environ.get("STUB_MUTABILITY", "IMMUTABLE"))
    sys.exit(0)
if "describe-images" in args:
    tag = next((arg.split("=", 1)[1] for arg in args
                if arg.startswith("imageTag=")), "")
    if os.environ.get("STUB_ALL_TAGS_TAKEN"):
        print(tag)
        sys.exit(0)
    with open(log, encoding="utf-8") as handle:
        pushed = any(line.startswith("docker push ")
                     and line.rstrip().endswith(":" + tag)
                     for line in handle)
    if pushed:
        print(tag)
        sys.exit(0)
    print("An error occurred (ImageNotFoundException)", file=sys.stderr)
    sys.exit(254)
if "get-login-password" in args:
    print("stub-password")
    sys.exit(0)
sys.exit(9)
"""

GO_STUB = """#!/usr/bin/env python3
import os, sys

with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as handle:
    handle.write("go " + " ".join(sys.argv[1:]) + "\\n")
sys.exit(int(os.environ.get("STUB_GO_STATUS", "0")))
"""

CURL_STUB = """#!/usr/bin/env python3
import os, sys

with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as handle:
    handle.write("curl " + " ".join(sys.argv[1:]) + "\\n")
sys.exit(int(os.environ.get("STUB_CURL_STATUS", "0")))
"""

STUBS = {
    "docker": DOCKER_STUB,
    "kubectl": KUBECTL_STUB,
    "aws": AWS_STUB,
    "go": GO_STUB,
    "curl": CURL_STUB,
}


def printed_tag(result):
    match = re.search(r"^Tag: (\S+)$", result.stdout, re.M)
    if match is None:
        raise AssertionError("no tag on stdout:\n" + result.stdout +
                             result.stderr)
    return match.group(1)


class DeliverScriptTests(unittest.TestCase):
    """scripts/local-lab/deliver.sh: build, smoke, push, side-load."""

    def deliver(self, *arguments, **environment):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        binary = root / "bin"
        binary.mkdir()
        for name, source in STUBS.items():
            path = binary / name
            path.write_text(source, encoding="utf-8")
            path.chmod(0o755)
        calls = root / "calls.log"
        calls.write_text("", encoding="utf-8")
        env = {
            **os.environ,
            "PATH": f"{binary}:{os.environ['PATH']}",
            "STUB_LOG": str(calls),
            "TMPDIR": str(root),
        }
        env.pop("AWS_PROFILE", None)
        env.update({key: str(value) for key, value in environment.items()})
        result = subprocess.run(
            ["bash", str(DELIVER), *arguments], env=env, cwd=str(REPO),
            text=True, capture_output=True,
        )
        return result, calls.read_text().splitlines()

    def test_script_parses_and_is_executable(self):
        self.assertTrue(DELIVER.exists(), f"{DELIVER} is missing")
        self.assertTrue(os.access(DELIVER, os.X_OK), "deliver.sh not executable")
        parsed = subprocess.run(["bash", "-n", str(DELIVER)],
                                capture_output=True, text=True)
        self.assertEqual(parsed.returncode, 0, parsed.stderr)

    def test_utc_timestamp_tag_with_attempt_one_by_default(self):
        result, _ = self.deliver()
        self.assertEqual(result.returncode, 0, result.stderr)
        tag = printed_tag(result)
        self.assertRegex(tag, TAG_PATTERN)
        stamp, attempt = tag.rsplit("-", 1)
        self.assertEqual(attempt, "1")
        self.assertEqual(len(stamp), 14)
        self.assertLess(
            abs((datetime.strptime(stamp, "%Y%m%d%H%M%S")
                 .replace(tzinfo=timezone.utc) - datetime.now(timezone.utc))
                .total_seconds()),
            300,
            "tag must start with the current UTC time",
        )

    def test_attempt_flag_sets_the_tag_suffix(self):
        result, calls = self.deliver("--attempt", "7")
        self.assertEqual(result.returncode, 0, result.stderr)
        tag = printed_tag(result)
        self.assertRegex(tag, TAG_PATTERN)
        self.assertTrue(tag.endswith("-7"), tag)
        self.assertIn(f"docker push {IMAGE_REPOSITORY}:{tag}", calls)

    def test_rejects_attempts_that_break_the_tag_format(self):
        for value in ("0", "01", "-1", "abc", "1.5", ""):
            with self.subTest(attempt=value):
                result, calls = self.deliver("--attempt", value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("attempt", result.stderr.lower())
                self.assertFalse([call for call in calls
                                  if call.startswith("docker ")])

    def test_pushes_and_side_loads_the_same_tag(self):
        result, calls = self.deliver()
        self.assertEqual(result.returncode, 0, result.stderr)
        tag = printed_tag(result)
        image = f"{IMAGE_REPOSITORY}:{tag}"
        self.assertIn(f"docker push {image}", calls)
        self.assertTrue(any(call.startswith(f"docker save {image}")
                            for call in calls), calls)
        self.assertIn("promote-local.yml", result.stdout)
        self.assertIn(tag, result.stdout.split("promote-local.yml", 1)[1])

    def test_imports_and_verifies_every_node(self):
        result, calls = self.deliver()
        self.assertEqual(result.returncode, 0, result.stderr)
        for node in NODES:
            with self.subTest(node=node):
                self.assertIn(
                    f"docker exec -i {node} ctr --namespace k8s.io "
                    "images import -", calls)
                self.assertIn(
                    f"docker exec {node} ctr --namespace k8s.io images ls -q",
                    calls)
        self.assertIn("4 node", result.stdout)

    def test_verification_survives_a_long_image_listing(self):
        # grep -q exits on the first match; under pipefail the writer's
        # SIGPIPE must not turn a found image into a failed delivery.
        result, _ = self.deliver(STUB_LS_PADDING="20000")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_node_access_is_checked_before_the_push(self):
        result, calls = self.deliver()
        self.assertEqual(result.returncode, 0, result.stderr)
        node_check = next(index for index, call in enumerate(calls)
                          if call.startswith("kubectl ") and "get nodes" in call)
        push = next(index for index, call in enumerate(calls)
                    if call.startswith("docker push "))
        self.assertLess(node_check, push)

    def test_stops_before_pushing_when_no_node_is_reachable(self):
        result, calls = self.deliver(STUB_NODE_COUNT="0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no nodes", result.stderr)
        self.assertFalse([call for call in calls
                          if call.startswith("docker push")])

    def test_rejects_any_context_but_docker_desktop(self):
        for context in ("kind-practice", "kind-local", "k3d-lab",
                        "docker-desktop-evil"):
            with self.subTest(context=context):
                result, calls = self.deliver(KUBE_CONTEXT=context)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("docker-desktop", result.stderr)
                self.assertFalse([call for call in calls
                                  if call.startswith("docker push")])

    def test_a_node_that_misses_the_image_fails_the_delivery(self):
        result, calls = self.deliver(
            STUB_NODE_IMAGES=f"{IMAGE_REPOSITORY}:1-1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("desktop-control-plane", result.stderr)
        self.assertTrue([call for call in calls
                         if call.startswith("docker push")])

    def test_refuses_to_overwrite_an_existing_tag(self):
        result, calls = self.deliver(STUB_ALL_TAGS_TAKEN="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("overwrite", result.stderr)
        self.assertFalse([call for call in calls
                          if call.startswith("docker push")])

    def test_requires_the_immutable_repository(self):
        result, calls = self.deliver(STUB_MUTABILITY="MUTABLE")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("IMMUTABLE", result.stderr)
        self.assertFalse([call for call in calls
                          if call.startswith("docker build")])

    def test_stops_when_floci_is_unreachable(self):
        result, calls = self.deliver(STUB_AWS_DOWN="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse([call for call in calls
                          if call.startswith("docker build")])

    def test_refuses_a_real_aws_profile(self):
        result, calls = self.deliver(AWS_PROFILE="production")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AWS_PROFILE", result.stderr)
        self.assertEqual(calls, [])

    def test_smoke_tests_readiness_and_health_before_the_push(self):
        result, calls = self.deliver()
        self.assertEqual(result.returncode, 0, result.stderr)
        ready = next(index for index, call in enumerate(calls)
                     if "/readyz" in call)
        health = next(index for index, call in enumerate(calls)
                      if "/healthz" in call)
        push = next(index for index, call in enumerate(calls)
                    if call.startswith("docker push "))
        self.assertLess(max(ready, health), push)
        self.assertTrue(any(call.startswith("go test") for call in calls), calls)
        self.assertTrue(any(call.startswith("docker build") for call in calls))


class PromotionTests(unittest.TestCase):
    """promote-local.yml promotes by immutable-by-convention tag (L4)."""

    def steps(self):
        return PROMOTE["jobs"]["propose"]["steps"]

    def named(self, name):
        matches = [step for step in self.steps() if step.get("name") == name]
        self.assertEqual(len(matches), 1, name)
        return matches[0]

    def test_input_is_run_attempt_tag(self):
        inputs = PROMOTE[True]["workflow_dispatch"]["inputs"]
        self.assertIn("image-tag", inputs)
        self.assertNotIn("image-digest", inputs)
        self.assertIn("image-tag", PROMOTE_TEXT)
        self.assertNotIn("image-digest", PROMOTE_TEXT)

    def test_tag_validation_rejects_zero_and_leading_zeros(self):
        script = self.named("Validate promotion input")["run"]
        cases = (
            ("123-1", True), ("1-1", True), ("4242-2", True), ("10-10", True),
            ("0-0", False), ("0-1", False), ("1-0", False), ("0123-2", False),
            ("1-02", False), ("", False), ("sha256:" + "a" * 64, False),
            ("123", False), ("123-", False), ("-1", False), ("a-1", False),
            ("1-2-3", False), (" 1-1", False), ("1-1 ", False),
        )
        for value, accepted in cases:
            with self.subTest(tag=value):
                result = subprocess.run(
                    ["bash", "-c", script],
                    env={**os.environ, "IMAGE_TAG": value},
                    text=True, capture_output=True,
                )
                self.assertEqual(result.returncode == 0, accepted,
                                 result.stderr)

    def test_tag_regex_is_the_lab_tag_pattern(self):
        self.assertIn(TAG_PATTERN, PROMOTE_TEXT)
        self.assertNotIn("[0-9]+-[0-9]+", PROMOTE_TEXT)

    def test_edits_only_the_image_tag(self):
        step = self.named("Update only the selected local backend image tag")
        code = textwrap.dedent(
            step["run"].split("python3 - <<'PY'\n", 1)[1].split("\nPY", 1)[0]
            + "\n")
        values = (
            "image:\n"
            f"  repository: {IMAGE_REPOSITORY}\n"
            '  tag: ""\n'
            "  pullPolicy: Never\n"
            "replicaCount: 1\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "backend-values.yaml"
            path.write_text(values)
            result = subprocess.run(
                [sys.executable, "-c", code],
                env={**os.environ, "IMAGE_TAG": "4242-2",
                     "VALUES_FILE": str(path)},
                text=True, capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            updated = path.read_text()
        self.assertEqual(updated, values.replace('  tag: ""', "  tag: 4242-2"),
                         "only the image tag line may change")

    def test_rejects_invalid_tag_and_foreign_repository(self):
        step = self.named("Update only the selected local backend image tag")
        code = textwrap.dedent(
            step["run"].split("python3 - <<'PY'\n", 1)[1].split("\nPY", 1)[0]
            + "\n")
        valid = (
            "image:\n"
            f"  repository: {IMAGE_REPOSITORY}\n"
            '  tag: ""\n'
            "  pullPolicy: Never\n"
        )
        cases = (
            ("4242-2", valid.replace("deal-engine/backend",
                                     "deal-engine/other"), False),
            ("bad", valid, False),
            ("4242", valid, False),
            ("0-0", valid, False),
            ("0123-2", valid, False),
            ("4242-2", valid + '  tag: ""\n', False),
            ("4242-2", valid.replace(REGISTRY, REGISTRY + ".evil"), False),
        )
        for tag, text, accepted in cases:
            with self.subTest(tag=tag, values=text):
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "backend-values.yaml"
                    path.write_text(text)
                    result = subprocess.run(
                        [sys.executable, "-c", code],
                        env={**os.environ, "IMAGE_TAG": tag,
                             "VALUES_FILE": str(path)},
                        text=True, capture_output=True,
                    )
                    self.assertEqual(result.returncode == 0, accepted,
                                     result.stderr)
                    self.assertEqual(path.read_text(), text,
                                     "a rejected promotion must not write")

    def test_asserts_single_changed_file(self):
        step = self.named("Open GitOps promotion PR")
        self.assertIn(
            'test "$(git -C gitops diff --name-only)" = "$expected_file"',
            step["run"])
        self.assertEqual(step["env"]["IMAGE_TAG"], "${{ inputs.image-tag }}")
        self.assertIn("backend-values.yaml", step["run"])

    def test_app_secret_is_scoped_to_a_protected_environment(self):
        # Repo secrets reach any dispatched branch; the App key must live in
        # an environment whose deployment branch policy admits only dev.
        job = PROMOTE["jobs"]["propose"]
        self.assertEqual(job["environment"], "gitops-promotion")
        # The guard must name the same single branch the environment admits
        # (deployment branch policy: dev), not a second source of truth.
        self.assertEqual(job["if"], "github.ref == 'refs/heads/dev'")
        self.assertIn("--ref dev", (REPO / "README.md").read_text())

    def test_keeps_app_token_flow(self):
        token = self.named("Create GitOps installation token")
        self.assertEqual(token["id"], "app-token")
        self.assertEqual(token["with"]["app-id"], "${{ vars.GITOPS_APP_ID }}")
        self.assertEqual(token["with"]["private-key"],
                         "${{ secrets.GITOPS_APP_PRIVATE_KEY }}")
        self.assertEqual(token["with"]["repositories"],
                         "dealengine-argo-ops")


class WorkflowIsolationTests(unittest.TestCase):
    def test_no_workflow_requests_a_self_hosted_runner(self):
        workflows = sorted(list(ROOT.glob("*.yml")) + list(ROOT.glob("*.yaml")))
        self.assertTrue(workflows, "no workflow files found")
        for path in workflows:
            with self.subTest(workflow=path.name):
                self.assertNotIn("self-hosted", path.read_text())

    def test_self_hosted_runner_workflows_are_deleted(self):
        for name in DELETED_WORKFLOWS:
            with self.subTest(workflow=name):
                self.assertFalse((ROOT / name).exists(), name)

    def test_aws_workflows_are_unchanged(self):
        for name, digest in AWS_WORKFLOWS.items():
            with self.subTest(workflow=name):
                data = (ROOT / name).read_bytes()
                self.assertEqual(hashlib.sha256(data).hexdigest(), digest)
                for marker in LOCAL_MARKERS:
                    self.assertNotIn(marker, data.decode())


if __name__ == "__main__":
    unittest.main()
