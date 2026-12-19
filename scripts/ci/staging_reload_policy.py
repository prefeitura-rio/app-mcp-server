import json
import re
from copy import deepcopy
from typing import Final, TypedDict


HASH_LABEL: Final = "rollouts-pod-template-hash"
RELOAD_ANNOTATION: Final = "reloader.stakater.com/last-reloaded-from"
POD_HASH: Final = re.compile(r"[a-z0-9]{1,63}")
IMAGE_BY_DIGEST: Final = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")


class PromotionRejected(RuntimeError):
    """O gate não pôde confirmar que a recarga pode avançar."""


class TemplateMetadata(TypedDict, total=False):
    labels: dict[str, str]
    annotations: dict[str, str]


class ImageSource(TypedDict):
    image: str


class ImageVolume(TypedDict):
    reference: str


class Volume(TypedDict, total=False):
    image: ImageVolume


class PodSpec(TypedDict, total=False):
    containers: list[ImageSource]
    initContainers: list[ImageSource]
    ephemeralContainers: list[ImageSource]
    volumes: list[Volume]


class PodTemplate(TypedDict):
    metadata: TemplateMetadata
    spec: PodSpec


class Owner(TypedDict):
    uid: str
    kind: str
    apiVersion: str
    controller: bool


def controlled_by(owners: list[Owner], uid: str, kind: str) -> bool:
    api_version = "argoproj.io/v1alpha1" if kind == "Rollout" else "apps/v1"
    return any(
        owner.get("controller") is True
        and owner["uid"] == uid
        and owner["kind"] == kind
        and owner["apiVersion"] == api_version
        for owner in owners
    )


def _pinned_images(spec: PodSpec) -> tuple[str, ...]:
    containers = (
        spec["containers"]
        + spec.get("initContainers", [])
        + spec.get("ephemeralContainers", [])
    )
    images = tuple(container["image"] for container in containers) + tuple(
        volume["image"]["reference"]
        for volume in spec.get("volumes", [])
        if "image" in volume
    )
    if not spec["containers"] or not all(
        IMAGE_BY_DIGEST.fullmatch(image) for image in images
    ):
        raise PromotionRejected(
            "Every image must be pinned by an explicit sha256 digest"
        )
    return images


def _template_without_reload(template: PodTemplate) -> str:
    normalized = deepcopy(template)
    metadata = normalized["metadata"]
    metadata.get("labels", {}).pop(HASH_LABEL, None)
    annotations = metadata.get("annotations", {})
    annotations.pop(RELOAD_ANNOTATION, None)
    if not annotations:
        metadata.pop("annotations", None)
    return json.dumps(normalized, sort_keys=True)


def require_reload_only(
    stable: PodTemplate, preview: PodTemplate, desired: PodTemplate
) -> None:
    """Compara RSs já defaultados pelo Kubernetes, sem ignorar outros campos do template."""
    annotation = preview["metadata"].get("annotations", {}).get(RELOAD_ANNOTATION)
    old_annotation = stable["metadata"].get("annotations", {}).get(RELOAD_ANNOTATION)
    desired_annotation = (
        desired["metadata"].get("annotations", {}).get(RELOAD_ANNOTATION)
    )
    if (
        not annotation
        or annotation == old_annotation
        or annotation != desired_annotation
    ):
        raise PromotionRejected(
            "The requested preview has no matching, changed Reloader annotation"
        )
    if not (
        _pinned_images(stable["spec"])
        == _pinned_images(preview["spec"])
        == _pinned_images(desired["spec"])
    ):
        raise PromotionRejected("Image references differ; use the normal deploy")
    if _template_without_reload(stable) != _template_without_reload(preview):
        raise PromotionRejected("Pod template changed beyond the Reloader annotation")
