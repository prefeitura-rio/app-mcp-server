#!/usr/bin/env python3
import json
import os
import re
import select
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from scripts.ci.staging_reload_policy import (
    HASH_LABEL,
    POD_HASH,
    PodTemplate,
    PromotionRejected,
    controlled_by,
    require_reload_only,
)


KUBECTL: Final = (
    "kubectl",
    "--context=gke_rj-superapp-staging_us-central1_application",
    "--namespace=mcp",
)
ROLLOUT: Final = "rollouts.argoproj.io/mcp"
E2E_RUNNER: Final = (
    Path(__file__).resolve().parents[2] / "src/tests/e2e/run_preview_e2e.py"
)


class PreviewNotReady(PromotionRejected):
    """O Service ainda não tem um pod pronto da revisão esperada."""


@dataclass(frozen=True, slots=True)
class PreviewPod:
    name: str
    uid: str
    containers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CheckedPreview:
    rollout_uid: str
    rollout_generation: int
    resource_version: str = field(compare=False)
    pause_started: str
    stable_revision: tuple[str, int]
    preview_revision: tuple[str, int]
    pod: PreviewPod


def kubectl(*args: str) -> str:
    result = subprocess.run(
        [*KUBECTL, "--request-timeout=15s", *args],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if result.returncode:
        # Erros da API podem incluir conteúdo de recursos. Não copie stderr.
        raise PromotionRejected(
            f"kubectl {args[0]} {args[1]} failed (exit {result.returncode})"
        )
    return result.stdout


def read_preview_pod(
    expected_hash: str, rs_uid: str, wanted: PreviewPod | None
) -> PreviewPod:
    endpoints = json.loads(kubectl("get", "endpoints/mcp-preview", "-o", "json"))
    for subset in endpoints.get("subsets", []):
        for address in subset.get("addresses", []):
            ref = address.get("targetRef", {})
            if ref.get("kind") != "Pod" or ref.get("namespace") != "mcp":
                continue
            if wanted is not None and ref["uid"] != wanted.uid:
                continue
            pod = json.loads(kubectl("get", f"pods/{ref['name']}", "-o", "json"))
            meta = pod["metadata"]
            if (
                meta["uid"] == ref["uid"]
                and not meta.get("deletionTimestamp")
                and meta.get("labels", {}).get(HASH_LABEL) == expected_hash
                and controlled_by(meta.get("ownerReferences", []), rs_uid, "ReplicaSet")
                and any(
                    c["type"] == "Ready" and c["status"] == "True"
                    for c in pod["status"].get("conditions", [])
                )
            ):
                containers = tuple(
                    sorted(c["containerID"] for c in pod["status"]["containerStatuses"])
                )
                if containers and all(containers):
                    return PreviewPod(meta["name"], meta["uid"], containers)
    raise PreviewNotReady(
        "No ready endpoint belonging to the expected preview ReplicaSet"
    )


def read_checked_preview(
    expected_hash: str, wanted: PreviewPod | None = None
) -> CheckedPreview:
    rollout = json.loads(kubectl("get", ROLLOUT, "-o", "json"))
    meta, spec, status = rollout["metadata"], rollout["spec"], rollout["status"]
    bluegreen = status["blueGreen"]
    strategy = spec["strategy"]["blueGreen"]
    stable_hash = status["stableRS"]
    pauses = status.get("pauseConditions", [])
    if not (
        not meta.get("deletionTimestamp")
        and not spec.get("paused")
        and strategy.get("autoPromotionEnabled") is False
        and strategy["activeService"] == "mcp"
        and strategy["previewService"] == "mcp-preview"
        and not status.get("abort")
        and not status.get("promoteFull")
        and status.get("controllerPause") is True
        and status.get("phase") == "Paused"
        and str(meta["generation"]) == status.get("observedGeneration")
        and len(pauses) == 1
        and pauses[0].get("reason") == "BlueGreenPause"
        and pauses[0].get("startTime")
        and status["currentPodHash"] == bluegreen["previewSelector"] == expected_hash
        and POD_HASH.fullmatch(stable_hash)
        and bluegreen["activeSelector"] == stable_hash != expected_hash
    ):
        raise PromotionRejected(
            "Expected an observed BlueGreenPause for the requested preview"
        )

    revisions: list[tuple[str, int]] = []
    templates: list[PodTemplate] = []
    for service, revision in (("mcp", stable_hash), ("mcp-preview", expected_hash)):
        selector = json.loads(kubectl("get", f"services/{service}", "-o", "json"))[
            "spec"
        ]["selector"]
        rs = json.loads(
            kubectl("get", f"replicasets.apps/mcp-{revision}", "-o", "json")
        )
        rs_meta, template = rs["metadata"], rs["spec"]["template"]
        if not (
            selector.get(HASH_LABEL) == revision
            and not rs_meta.get("deletionTimestamp")
            and rs_meta.get("labels", {}).get(HASH_LABEL) == revision
            and template["metadata"].get("labels", {}).get(HASH_LABEL) == revision
            and controlled_by(
                rs_meta.get("ownerReferences", []), meta["uid"], "Rollout"
            )
        ):
            raise PromotionRejected(
                "Selectors do not identify ReplicaSets controlled by this Rollout"
            )
        revisions.append((rs_meta["uid"], rs_meta["generation"]))
        templates.append(template)

    stable, preview = templates
    require_reload_only(stable, preview, spec["template"])
    pod = read_preview_pod(expected_hash, revisions[1][0], wanted)
    return CheckedPreview(
        meta["uid"],
        meta["generation"],
        meta["resourceVersion"],
        pauses[0]["startTime"],
        revisions[0],
        revisions[1],
        pod,
    )


def run_preview_e2e(pod: PreviewPod) -> None:
    with subprocess.Popen(
        [*KUBECTL, "port-forward", "--address=127.0.0.1", f"pod/{pod.name}", ":80"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ) as forward:
        try:
            stream = forward.stdout
            if stream is None or not select.select([stream], [], [], 40)[0]:
                raise PromotionRejected("Preview port-forward did not become ready")
            port = re.fullmatch(
                r"Forwarding from 127\.0\.0\.1:([0-9]+) -> 80\n", stream.readline()
            )
            if port is None:
                raise PromotionRejected(
                    "Preview port-forward did not establish a loopback tunnel"
                )
            result = subprocess.run(
                [sys.executable, str(E2E_RUNNER), "--reload"],
                env={
                    **os.environ,
                    "PREVIEW_BASE_URL": f"http://127.0.0.1:{port[1]}",
                    "no_proxy": "127.0.0.1",
                },
                check=False,
                timeout=300,
            )
            if result.returncode or forward.poll() is not None:
                raise PromotionRejected("Pinned preview did not pass E2E")
        finally:
            forward.kill()


def promote_reload(expected_hash: str) -> None:
    if not POD_HASH.fullmatch(expected_hash):
        raise PromotionRejected(
            "preview_hash must be a nonempty alphanumeric Rollout hash"
        )

    for attempt in range(13):
        try:
            checked = read_checked_preview(expected_hash)
            break
        except PreviewNotReady:
            if attempt == 12:
                raise
            time.sleep(5)

    print(f"Running E2E against requested preview {expected_hash}", flush=True)
    run_preview_e2e(checked.pod)
    current = read_checked_preview(expected_hash, checked.pod)
    if checked != current:
        raise PromotionRejected(
            "Rollout, ReplicaSet, pause or tested pod changed during E2E"
        )

    # Mesmo efeito do promote BlueGreen sem --full, mas com CAS no status.
    # Não repita um patch rejeitado: seria uma aprovação de outro snapshot.
    patch = [
        {"op": "test", "path": "/metadata/uid", "value": current.rollout_uid},
        {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": current.resource_version,
        },
        {"op": "test", "path": "/status/currentPodHash", "value": expected_hash},
        {
            "op": "test",
            "path": "/status/blueGreen/previewSelector",
            "value": expected_hash,
        },
        {"op": "remove", "path": "/status/pauseConditions"},
    ]
    kubectl(
        "patch", ROLLOUT, "--subresource=status", "--type=json", "-p", json.dumps(patch)
    )

    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        rollout = json.loads(kubectl("get", ROLLOUT, "-o", "json"))
        status = rollout["status"]
        if (
            rollout["metadata"]["uid"] != current.rollout_uid
            or status.get("currentPodHash") != expected_hash
        ):
            raise PromotionRejected(
                "Rollout changed before promotion could be confirmed"
            )
        if (
            status.get("phase") == "Healthy"
            and not status.get("pauseConditions")
            and status.get("observedGeneration")
            == str(rollout["metadata"]["generation"])
            and status["blueGreen"]["activeSelector"]
            == status["stableRS"]
            == expected_hash
        ):
            print(f"Tested preview {expected_hash} is active and healthy")
            return
        time.sleep(5)
    raise PromotionRejected(
        "Timed out confirming the tested preview became active and healthy"
    )


if __name__ == "__main__":
    try:
        promote_reload(os.environ.get("EXPECTED_PREVIEW_HASH", ""))
    except PromotionRejected as exc:
        sys.exit(str(exc))
    except (OSError, subprocess.TimeoutExpired, KeyError, TypeError, ValueError):
        sys.exit("Unable to check or confirm staging reload; no abort or retry issued")
