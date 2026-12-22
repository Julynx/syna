"""Build and select a cached pod image with base dependencies preinstalled.

The pod image is immutable and shared read-only by every container. Each
session still gets its own writable layer, workspace, state, and upload
volumes. Only the packages that pod initialization would otherwise
install with apt on every switch are baked in.
"""

from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path
from typing import Any

from bollard.image import Image

from .config import get_logger
from .paths import asset_path

POD_IMAGE_REPOSITORY = "syna-pod"
POD_IMAGE_DOCKERFILE = "pod.Dockerfile"


def dockerfile_text(base_image: str) -> str:
    """Render the pod Dockerfile for the selected base image."""
    template = asset_path(POD_IMAGE_DOCKERFILE).read_text(encoding="utf-8")
    if "{{BASE_IMAGE}}" not in template:
        raise RuntimeError(f"{POD_IMAGE_DOCKERFILE} has no base image marker.")
    return template.replace("{{BASE_IMAGE}}", base_image)


def pod_image_tag(base_image: str) -> str:
    """Return the content-addressed tag for a pod image recipe."""
    recipe = dockerfile_text(base_image).encode("utf-8")
    digest = hashlib.sha256(recipe).hexdigest()[:12]
    return f"{POD_IMAGE_REPOSITORY}:{digest}"


def _normalized_tag(tag: str) -> str:
    """Drop Docker's implicit Docker Hub prefix before comparing tags."""
    normalized = tag.removeprefix("docker.io/library/")
    normalized = normalized.removeprefix("docker.io/")
    return normalized.removeprefix("localhost/")


def image_exists(client: Any, tag: str) -> bool:
    """Whether the engine already has an image with exactly this tag."""
    wanted = _normalized_tag(tag)
    try:
        images = client.list_images()
    except Exception:
        return False
    for image in images:
        tags = getattr(image, "tags", None) or []
        if any(_normalized_tag(existing) == wanted for existing in tags):
            return True
    return False


def build_pod_image(client: Any, base_image: str) -> str | None:
    """Build and tag the pod image; return its tag or None on failure."""
    logger = get_logger()
    tag = pod_image_tag(base_image)
    build_error: str | None = None
    try:
        recipe = dockerfile_text(base_image)
        with tempfile.TemporaryDirectory(prefix="syna-pod-image-") as context:
            Path(context, "Dockerfile").write_text(recipe, encoding="utf-8")
            logger.info("Building preinstalled pod image %s", tag)
            events = Image.build(client, context, tag, progress=True)
            for event in events:
                error = event.get("error") or event.get("errorDetail")
                if error:
                    build_error = str(error)
    except Exception:
        logger.exception("Pod image build raised an exception.")
        return None
    if build_error:
        logger.warning("Pod image build failed: %s", build_error)
        return None
    if not image_exists(client, tag):
        logger.warning("Pod image build completed without producing %s.", tag)
        return None
    logger.info("Preinstalled pod image ready: %s", tag)
    return tag


def ensure_pod_image(client: Any, base_image: str) -> str | None:
    """Return the cached pod image, building it once when it is missing."""
    tag = pod_image_tag(base_image)
    if image_exists(client, tag):
        return tag
    return build_pod_image(client, base_image)
