import json
from copy import deepcopy

import pytest

from scripts.ci import promote_staging_reload as reload
from scripts.ci.staging_reload_policy import HASH_LABEL, RELOAD_ANNOTATION


HASH = "695fd898b9"
STABLE = "85dd66bf56"
IMAGE = "registry.example.invalid/mcp:current@sha256:" + "a" * 64
INIT_IMAGE = "registry.example.invalid/init@sha256:" + "b" * 64
PREVIEW_RS = f"replicasets.apps/mcp-{HASH}"
STABLE_RS = f"replicasets.apps/mcp-{STABLE}"
POD = "pods/mcp-preview-test"


def replica_set(pod_hash: str) -> dict:
    return {
        "metadata": {
            "uid": f"rs-{pod_hash}",
            "generation": 2,
            "labels": {HASH_LABEL: pod_hash},
            "ownerReferences": [
                {
                    "uid": "rollout-uid",
                    "kind": "Rollout",
                    "apiVersion": "argoproj.io/v1alpha1",
                    "controller": True,
                }
            ],
        },
        "spec": {
            "template": {
                "metadata": {"labels": {"app": "mcp", HASH_LABEL: pod_hash}},
                "spec": {
                    "containers": [{"name": "mcp", "image": IMAGE}],
                    "initContainers": [{"name": "init", "image": INIT_IMAGE}],
                    "dnsPolicy": "ClusterFirst",
                },
            }
        },
    }


class Cluster:
    def __init__(self) -> None:
        stable, preview = replica_set(STABLE), replica_set(HASH)
        template = preview["spec"]["template"]
        template["metadata"]["annotations"] = {
            RELOAD_ANNOTATION: '{"type":"CONFIGMAP"}'
        }
        desired = deepcopy(template)
        desired["metadata"]["labels"].pop(HASH_LABEL)
        desired["spec"].pop("dnsPolicy")
        self.rollout = {
            "metadata": {
                "uid": "rollout-uid",
                "generation": 4,
                "resourceVersion": "71",
            },
            "spec": {
                "strategy": {
                    "blueGreen": {
                        "activeService": "mcp",
                        "previewService": "mcp-preview",
                        "autoPromotionEnabled": False,
                    }
                },
                "template": desired,
            },
            "status": {
                "observedGeneration": "4",
                "phase": "Paused",
                "controllerPause": True,
                "pauseConditions": [
                    {"reason": "BlueGreenPause", "startTime": "2000-01-01T00:00:00Z"}
                ],
                "currentPodHash": HASH,
                "stableRS": STABLE,
                "blueGreen": {"previewSelector": HASH, "activeSelector": STABLE},
            },
        }
        self.resources = {
            reload.ROLLOUT: self.rollout,
            STABLE_RS: stable,
            PREVIEW_RS: preview,
            "services/mcp": {"spec": {"selector": {"app": "mcp", HASH_LABEL: STABLE}}},
            "services/mcp-preview": {
                "spec": {"selector": {"app": "mcp", HASH_LABEL: HASH}}
            },
            "endpoints/mcp-preview": {
                "subsets": [
                    {
                        "addresses": [
                            {
                                "targetRef": {
                                    "kind": "Pod",
                                    "namespace": "mcp",
                                    "name": "mcp-preview-test",
                                    "uid": "pod-uid",
                                }
                            }
                        ]
                    }
                ]
            },
            POD: {
                "metadata": {
                    "name": "mcp-preview-test",
                    "uid": "pod-uid",
                    "labels": {HASH_LABEL: HASH},
                    "ownerReferences": [
                        {
                            "uid": f"rs-{HASH}",
                            "kind": "ReplicaSet",
                            "apiVersion": "apps/v1",
                            "controller": True,
                        }
                    ],
                },
                "status": {
                    "conditions": [{"type": "Ready", "status": "True"}],
                    "containerStatuses": [
                        {"containerID": "containerd://test-container"}
                    ],
                },
            },
        }
        self.events: list[str] = []
        self.patch_attempts = 0
        self.race: str | None = None

    def kubectl(self, verb: str, resource: str, *args: str) -> str:
        if verb == "get":
            return json.dumps(self.resources[resource])

        assert (verb, resource, args[:3]) == (
            "patch",
            reload.ROLLOUT,
            ("--subresource=status", "--type=json", "-p"),
        )
        self.patch_attempts += 1
        if self.race == "resource-version":
            self.rollout["metadata"]["resourceVersion"] = "73"
        if self.race == "rollout-replaced":
            self.rollout["metadata"]["resourceVersion"] = "73"
            self.rollout["status"]["currentPodHash"] = "newhash"
            self.rollout["status"]["blueGreen"]["previewSelector"] = "newhash"
        ops = json.loads(args[3])
        assert ops[-1] == {"op": "remove", "path": "/status/pauseConditions"}
        assert {op["path"] for op in ops[:-1]} == {
            "/metadata/uid",
            "/metadata/resourceVersion",
            "/status/currentPodHash",
            "/status/blueGreen/previewSelector",
        }
        for op in ops[:-1]:
            stored = self.rollout
            for key in op["path"].lstrip("/").split("/"):
                stored = stored[key]
            assert op["op"] == "test"
            if stored != op["value"]:
                raise reload.PromotionRejected("Test precondition failed")
        self.events.append("patched")
        status = self.rollout["status"]
        del status["pauseConditions"]
        status["phase"] = "Healthy"
        status["stableRS"] = HASH
        status["blueGreen"]["activeSelector"] = HASH
        return ""

    def e2e(self, pod: reload.PreviewPod) -> None:
        assert (pod.name, pod.uid) == ("mcp-preview-test", "pod-uid")
        self.events.append("e2e")
        self.rollout["metadata"]["resourceVersion"] = "72"


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch) -> Cluster:
    fixture = Cluster()
    monkeypatch.setattr(reload, "kubectl", fixture.kubectl)
    monkeypatch.setattr(reload, "run_preview_e2e", fixture.e2e)
    monkeypatch.setattr(reload.time, "sleep", lambda _: None)
    return fixture


def test_reload_tests_the_expected_pod_before_promoting(cluster: Cluster) -> None:
    reload.promote_reload(HASH)

    assert cluster.events == ["e2e", "patched"]
    assert cluster.rollout["status"]["blueGreen"]["activeSelector"] == HASH


def test_repeat_never_promotes_again(cluster: Cluster) -> None:
    reload.promote_reload(HASH)

    with pytest.raises(reload.PromotionRejected):
        reload.promote_reload(HASH)

    assert cluster.patch_attempts == 1


@pytest.mark.parametrize("invalid_hash", ["", "$(command)", "hash\n", "abc-def"])
def test_invalid_input_does_not_contact_cluster(
    monkeypatch: pytest.MonkeyPatch, invalid_hash: str
) -> None:
    def unexpected_call(*args: str) -> str:
        pytest.fail("invalid hash reached kubectl")

    monkeypatch.setattr(reload, "kubectl", unexpected_call)

    with pytest.raises(reload.PromotionRejected):
        reload.promote_reload(invalid_hash)


@pytest.mark.parametrize(
    ("resource", "path", "value"),
    [
        (reload.ROLLOUT, ("status", "observedGeneration"), "3"),
        (
            reload.ROLLOUT,
            ("status", "pauseConditions", 0, "reason"),
            "InconclusiveAnalysis",
        ),
        (reload.ROLLOUT, ("status", "blueGreen", "previewSelector"), "different"),
        (PREVIEW_RS, ("metadata", "ownerReferences", 0, "uid"), "foreign-rollout"),
        (STABLE_RS, ("metadata", "ownerReferences", 0, "controller"), False),
        (PREVIEW_RS, ("spec", "template", "metadata", "annotations"), {}),
        (
            PREVIEW_RS,
            ("spec", "template", "metadata", "annotations", "other"),
            "changed",
        ),
        (PREVIEW_RS, ("spec", "template", "spec", "serviceAccountName"), "different"),
        (
            PREVIEW_RS,
            ("spec", "template", "spec", "containers", 0, "image"),
            IMAGE.replace("a" * 64, "c" * 64),
        ),
        (
            PREVIEW_RS,
            ("spec", "template", "spec", "containers", 0, "image"),
            IMAGE.replace(":current@", ":other@"),
        ),
        (
            STABLE_RS,
            ("spec", "template", "spec", "initContainers", 0, "image"),
            "registry.example.invalid/init:unpinned",
        ),
        (
            reload.ROLLOUT,
            ("spec", "template", "spec", "containers", 0, "image"),
            "registry.example.invalid/mcp:unpinned",
        ),
        ("services/mcp-preview", ("spec", "selector", HASH_LABEL), STABLE),
        (POD, ("metadata", "ownerReferences", 0, "uid"), "foreign-rs"),
        (POD, ("status", "conditions", 0, "status"), "False"),
    ],
)
def test_ineligible_preview_never_runs_e2e_or_promotes(
    cluster: Cluster, resource, path, value
) -> None:
    item = cluster.resources[resource]
    for key in path[:-1]:
        item = item[key]
    item[path[-1]] = value

    with pytest.raises(reload.PromotionRejected):
        reload.promote_reload(HASH)

    assert cluster.events == []
    assert cluster.patch_attempts == 0


def test_failed_e2e_leaves_pause_and_active_revision_untouched(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_after_start(pod: reload.PreviewPod) -> None:
        cluster.e2e(pod)
        raise reload.PromotionRejected("E2E failed")

    monkeypatch.setattr(reload, "run_preview_e2e", fail_after_start)

    with pytest.raises(reload.PromotionRejected):
        reload.promote_reload(HASH)

    assert cluster.patch_attempts == 0
    assert cluster.rollout["status"]["phase"] == "Paused"
    assert cluster.rollout["status"]["blueGreen"]["activeSelector"] == STABLE


@pytest.mark.parametrize(
    "replacement",
    ["preview-hash", "rs-uid", "rs-template", "rollout-generation", "container"],
)
def test_recheck_rejects_replaced_revision_or_tested_container(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch, replacement: str
) -> None:
    def change_after_e2e(pod: reload.PreviewPod) -> None:
        cluster.e2e(pod)
        if replacement == "preview-hash":
            cluster.rollout["status"]["blueGreen"]["previewSelector"] = "newhash"
        if replacement == "rs-uid":
            cluster.resources[PREVIEW_RS]["metadata"]["uid"] = "replacement-rs"
        if replacement == "rs-template":
            cluster.resources[PREVIEW_RS]["spec"]["template"]["spec"][
                "serviceAccountName"
            ] = "different"
        if replacement == "rollout-generation":
            cluster.rollout["metadata"]["generation"] = 5
            cluster.rollout["status"]["observedGeneration"] = "5"
        if replacement == "container":
            cluster.resources[POD]["status"]["containerStatuses"][0]["containerID"] = (
                "containerd://replacement"
            )

    monkeypatch.setattr(reload, "run_preview_e2e", change_after_e2e)

    with pytest.raises(reload.PromotionRejected):
        reload.promote_reload(HASH)

    assert cluster.patch_attempts == 0


@pytest.mark.parametrize("race", ["resource-version", "rollout-replaced"])
def test_status_patch_refuses_race_without_retry_or_abort(
    cluster: Cluster, race: str
) -> None:
    cluster.race = race

    with pytest.raises(reload.PromotionRejected):
        reload.promote_reload(HASH)

    assert cluster.events == ["e2e"]
    assert cluster.patch_attempts == 1
    assert cluster.rollout["status"]["blueGreen"]["activeSelector"] == STABLE
