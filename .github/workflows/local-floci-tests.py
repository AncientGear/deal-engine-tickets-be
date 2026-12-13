"""Offline workflow checks; requires the existing CI dependency PyYAML."""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
PUBLISH = yaml.safe_load((ROOT / "publish-floci.yml").read_text())
CALLER = yaml.safe_load((ROOT / "local-delivery.yml").read_text())
STEPS = PUBLISH["jobs"]["publish"]["steps"]
PROMOTE = yaml.safe_load((ROOT / "promote-local.yml").read_text())
AMD64_TEXT = (ROOT / "local-delivery-amd64.yml").read_text()
AMD64 = yaml.safe_load(AMD64_TEXT)
PROMOTE_TEXT = (ROOT / "promote-local.yml").read_text()
REGISTRY = "000000000000.dkr.ecr.us-east-2.localhost:4566"
AWS_WORKFLOWS = ("ci.yml", "publish-ecr.yml", "gitops-access-check.yml")
LOCAL_MARKERS = ("floci", "FLOCI", "docker-desktop", "local-delivery",
                 "ctr --namespace")
CONTEXT_GUARD = ('"$KUBE_CONTEXT" =~ '
                 "^(docker-desktop|kind-[a-z0-9-]+|k3d-[a-z0-9-]+)$")


def inline_python(step):
    return step["run"].split("python3 -c '\n", 1)[1].split("\n')", 1)[0]


def invoke(code, value):
    # YAML block indentation remains inside the embedded Python program.
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        input=value, text=True, capture_output=True,
    )


def promote_steps():
    return PROMOTE["jobs"]["propose"]["steps"]


def named(steps, name):
    matches = [step for step in steps if step.get("name") == name]
    if len(matches) != 1:
        raise AssertionError(f"expected one step named {name!r}")
    return matches[0]


def heredoc(script, marker="python3 - <<'PY'"):
    return textwrap.dedent(
        script.split(marker + "\n", 1)[1].split("\nPY", 1)[0] + "\n")


class LocalDeliveryTests(unittest.TestCase):
    def test_shell_syntax(self):
        for step in STEPS:
            if "run" in step:
                result = subprocess.run(
                    ["bash", "-n"], input=step["run"],
                    text=True, capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_source_run_gate(self):
        code = inline_python(STEPS[0])
        run = {"path": ".github/workflows/ci.yml", "event": "push",
               "head_branch": "dev", "status": "completed",
               "conclusion": "success", "head_sha": "a" * 40,
               "run_attempt": 2}
        result = invoke(code, json.dumps(run))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "backend-image-" + "a" * 40 + "-2\n")
        for field, value in (
            ("path", ".github/workflows/other.yml"),
            ("event", "pull_request"), ("head_branch", "prod"),
            ("status", "in_progress"), ("conclusion", "failure"),
        ):
            with self.subTest(field=field):
                invalid = dict(run, **{field: value})
                self.assertNotEqual(
                    invoke(code, json.dumps(invalid)).returncode, 0)

    def test_exact_push_digest(self):
        code = inline_python(STEPS[2])
        digest = "sha256:" + "a" * 64
        result = invoke(code, "tag: digest: " + digest + " size: 123\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, digest + "\n")
        for value in ("", "digest: sha256:bad", "digest: " + digest + "f",
                      "digest: " + digest + "\ndigest: " + digest):
            self.assertNotEqual(invoke(code, value).returncode, 0)

    def test_publication_contract(self):
        job = PUBLISH["jobs"]["publish"]
        self.assertIn("self-hosted", job["runs-on"])
        self.assertIn("local-delivery", job["runs-on"])
        self.assertIn("workflow_dispatch", job["if"])
        self.assertIn("refs/heads/dev", job["if"])
        self.assertEqual(STEPS[1]["with"]["run-id"],
                         "${{ inputs.source-run-id }}")
        script = STEPS[2]["run"]
        self.assertIn('--endpoint-url "$FLOCI_ENDPOINT_URL"', script)
        self.assertIn('[[ "$mutability" == IMMUTABLE ]]', script)
        self.assertIn('[[ "$recorded" == "$digest" ]]', script)
        self.assertIn('[[ "$platform" == linux/arm64 ]]', script)
        self.assertNotIn("docker build", script)
        self.assertEqual(CALLER["jobs"]["publish"]["uses"],
                         "./.github/workflows/publish-floci.yml")


class LocalPromotionTests(unittest.TestCase):
    """promote-local.yml promotes by immutable-by-convention tag (L4)."""

    def test_input_is_run_attempt_tag(self):
        inputs = PROMOTE[True]["workflow_dispatch"]["inputs"]
        self.assertIn("image-tag", inputs)
        self.assertNotIn("image-digest", inputs)
        self.assertIn("image-tag", PROMOTE_TEXT)
        self.assertNotIn("image-digest", PROMOTE_TEXT)

    def test_tag_validation(self):
        script = named(promote_steps(), "Validate promotion input")["run"]
        cases = (
            ("123-1", True), ("1-1", True), ("0-0", True),
            ("", False), ("sha256:" + "a" * 64, False), ("123", False),
            ("123-", False), ("-1", False), ("a-1", False), ("1-2-3", False),
            (" 1-1", False), ("1-1 ", False), ("0123-2", True),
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

    def test_edits_only_the_image_tag(self):
        step = named(promote_steps(),
                     "Update only the selected local backend image tag")
        code = heredoc(step["run"])
        values = (
            "image:\n"
            f"  repository: {REGISTRY}/deal-engine/backend\n"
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
        self.assertEqual(
            updated,
            values.replace('  tag: ""', "  tag: 4242-2"),
            "only the image tag line may change",
        )

    def test_rejects_invalid_tag_and_foreign_repository(self):
        step = named(promote_steps(),
                     "Update only the selected local backend image tag")
        code = heredoc(step["run"])
        valid = (
            "image:\n"
            f"  repository: {REGISTRY}/deal-engine/backend\n"
            '  tag: ""\n'
            "  pullPolicy: Never\n"
        )
        cases = (
            ("4242-2", valid.replace("deal-engine/backend",
                                     "deal-engine/other"), False),
            ("bad", valid, False),
            ("4242", valid, False),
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
        step = named(promote_steps(), "Open GitOps promotion PR")
        self.assertIn(
            'test "$(git -C gitops diff --name-only)" = "$expected_file"',
            step["run"])
        self.assertEqual(
            step["env"]["IMAGE_TAG"], "${{ inputs.image-tag }}")
        self.assertIn("backend-values.yaml", step["run"])
        self.assertIn("tag", step["run"].split("body=", 1)[1].lower())
        self.assertIn("IMAGE_TAG", step["run"].split("body=", 1)[1])

    def test_app_secret_is_scoped_to_a_protected_environment(self):
        # Repo secrets reach any dispatched branch; the App key must live in
        # an environment whose deployment branch policy admits only dev.
        job = PROMOTE["jobs"]["propose"]
        self.assertEqual(job["environment"], "gitops-promotion")
        self.assertEqual(
            job["if"], "github.ref == format('refs/heads/{0}', "
                       "github.event.repository.default_branch)")

    def test_keeps_app_token_flow(self):
        token = named(promote_steps(), "Create GitOps installation token")
        self.assertEqual(token["id"], "app-token")
        self.assertEqual(token["with"]["app-id"], "${{ vars.GITOPS_APP_ID }}")
        self.assertEqual(token["with"]["private-key"],
                         "${{ secrets.GITOPS_APP_PRIVATE_KEY }}")
        self.assertEqual(token["with"]["repositories"],
                         "dealengine-argo-ops")


class LocalAmd64LabTests(unittest.TestCase):
    """local-delivery-amd64.yml tags, pushes and side-loads the lab image."""

    def job(self):
        return AMD64["jobs"]["publish"]

    def test_registry_and_immutable_tag(self):
        inputs = AMD64[True]["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["registry"]["default"], REGISTRY)
        self.assertEqual(inputs["kube-context"]["default"], "docker-desktop")
        env = self.job()["env"]
        self.assertEqual(env["IMAGE_TAG"],
                         "${{ github.run_id }}-${{ github.run_attempt }}")
        self.assertEqual(env["KUBE_CONTEXT"], "${{ inputs.kube-context }}")
        self.assertNotIn(":5100", AMD64_TEXT)
        script = named(self.job()["steps"],
                       "Validate runner and Floci repository")["run"]
        self.assertIn('[[ "$IMAGE_TAG" =~ ^[0-9]+-[0-9]+$ ]]', script)
        self.assertIn(CONTEXT_GUARD, script)

    def test_pushes_the_promotion_tag(self):
        script = named(self.job()["steps"],
                       "Push and verify Floci digest")["run"]
        self.assertIn('image="$IMAGE_REPOSITORY:$IMAGE_TAG"', script)
        self.assertIn('docker push "$image"', script)
        self.assertIn('"$REGISTRY/$REPOSITORY"', script)
        self.assertIn("$GITHUB_STEP_SUMMARY", script)

    def test_side_load_step_runs_after_the_push(self):
        names = [step.get("name") for step in self.job()["steps"]]
        push = names.index("Push and verify Floci digest")
        load = names.index("Side-load the promoted tag into every local node")
        self.assertLess(push, load)
        script = named(self.job()["steps"],
                       "Side-load the promoted tag into every local node")["run"]
        self.assertIn('kubectl --context "$KUBE_CONTEXT" get nodes', script)
        self.assertIn('docker exec -i "$node"', script)
        self.assertIn("ctr --namespace k8s.io images import -", script)
        self.assertIn('docker save "$image"', script)
        self.assertIn('grep -qx "docker.io/$image\\|$image"', script)
        self.assertIn("$GITHUB_STEP_SUMMARY", script)

    def side_load_script(self):
        return named(self.job()["steps"],
                     "Side-load the promoted tag into every local node")["run"]

    def run_side_load(self, node_archives):
        """Run the real step against stub kubectl/docker binaries."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "bin"
            binary.mkdir()
            calls = root / "calls.log"
            docker = binary / "docker"
            docker.write_text(textwrap.dedent(f"""\
                #!/usr/bin/env python3
                import os, sys
                args = sys.argv[1:]
                with open({str(calls)!r}, "a") as log:
                    log.write(" ".join(args) + "\\n")
                if args[0] == "save":
                    index = args.index("--output") if "--output" in args \\
                        else args.index("-o")
                    with open(args[index + 1], "wb") as archive:
                        archive.write(b"archive")
                    sys.exit(0)
                if args[:2] == ["image", "inspect"]:
                    sys.exit(0)
                if args[0] == "exec":
                    if "import" in args:
                        sys.stdin.buffer.read()
                        sys.exit(0)
                    if "ls" in args:
                        print(os.environ.get("NODE_IMAGES", "").replace(",", "\\n"))
                        sys.exit(0)
                sys.exit(9)
                """))
            docker.chmod(0o755)
            kubectl = binary / "kubectl"
            kubectl.write_text(textwrap.dedent("""\
                #!/usr/bin/env python3
                import sys
                if "get" in sys.argv and "nodes" in sys.argv:
                    print("desktop-control-plane")
                    print("desktop-worker")
                    print("desktop-worker2")
                    print("desktop-worker3")
                    sys.exit(0)
                sys.exit(9)
                """))
            kubectl.chmod(0o755)
            summary = root / "summary.md"
            summary.write_text("")
            image = f"{REGISTRY}/deal-engine/backend:4242-2"
            env = {
                **os.environ,
                "PATH": f"{binary}:{os.environ['PATH']}",
                "RUNNER_TEMP": str(root),
                "GITHUB_STEP_SUMMARY": str(summary),
                "IMAGE_REPOSITORY": f"{REGISTRY}/deal-engine/backend",
                "IMAGE_TAG": "4242-2",
                "KUBE_CONTEXT": "docker-desktop",
                "NODE_IMAGES": node_archives,
            }
            result = subprocess.run(
                ["bash", "-c", self.side_load_script()],
                env=env, text=True, capture_output=True,
            )
            log = calls.read_text().splitlines()
            return result, log, summary.read_text(), image

    def test_side_load_imports_and_verifies_every_node(self):
        image = f"{REGISTRY}/deal-engine/backend:4242-2"
        result, log, summary, expected = self.run_side_load(image)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = "\n".join(log)
        for node in ("desktop-control-plane", "desktop-worker",
                     "desktop-worker2", "desktop-worker3"):
            with self.subTest(node=node):
                self.assertIn(f"exec -i {node} ctr --namespace k8s.io "
                              "images import -", calls)
                self.assertIn(f"exec {node} ctr --namespace k8s.io images ls",
                              calls)
        self.assertIn(expected, summary)
        self.assertIn("4 node", summary)

    def test_side_load_fails_when_a_node_lacks_the_image(self):
        for present in ("", f"{REGISTRY}/deal-engine/backend:1-1"):
            with self.subTest(images=present):
                result, _, summary, _ = self.run_side_load(present)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("4242-2", summary)

    def test_side_load_refuses_a_non_local_context(self):
        self.assertIn(CONTEXT_GUARD, self.side_load_script())

    def test_references_the_same_registry_port_as_the_argo_values(self):
        self.assertIn(REGISTRY, AMD64_TEXT)
        self.assertNotIn("localhost:5100", AMD64_TEXT)


class AwsWorkflowIsolationTests(unittest.TestCase):
    def test_aws_workflows_stay_free_of_local_lab_wiring(self):
        for name in AWS_WORKFLOWS:
            text = (ROOT / name).read_text()
            for marker in LOCAL_MARKERS:
                with self.subTest(workflow=name, marker=marker):
                    self.assertNotIn(marker, text)


if __name__ == "__main__":
    unittest.main()
