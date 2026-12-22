"""Tests for the cached pod image and container image selection."""

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite

from syna import pod_image, pod_init, state


class _Image:
    def __init__(self, tags):
        self.tags = list(tags)


class _ListingClient:
    def __init__(self, tags=()):
        self.tags = list(tags)
        self.calls = []

    def list_images(self):
        return [_Image(self.tags)] if self.tags else []

    def run_container(self, image, **kwargs):
        self.calls.append((image, kwargs))
        return object()


def test_pod_image_recipe_contains_expected_packages_and_changes_with_base():
    recipe = pod_image.dockerfile_text(state.CONTAINER_IMAGE)
    assert state.CONTAINER_IMAGE in recipe
    assert "dnscrypt-proxy" in recipe
    assert "git" in recipe
    first = pod_image.pod_image_tag(state.CONTAINER_IMAGE)
    second = pod_image.pod_image_tag("python:3.13-slim")
    assert first.startswith("syna-pod:")
    assert first != second
    assert first == pod_image.pod_image_tag(state.CONTAINER_IMAGE)


def test_image_exists_normalizes_docker_hub_library_tag(monkeypatch):
    tag = pod_image.pod_image_tag(state.CONTAINER_IMAGE)
    client = _ListingClient([f"docker.io/library/{tag}"])
    assert pod_image.image_exists(client, tag) is True
    assert pod_image.image_exists(_ListingClient([f"localhost/{tag}"]), tag) is True
    assert pod_image.image_exists(client, "syna-pod:missing") is False


def test_active_image_uses_prebuilt_image_and_falls_back_when_missing(monkeypatch):
    tag = pod_image.pod_image_tag(state.CONTAINER_IMAGE)
    monkeypatch.setattr(state, "_active_pod_image", None)
    monkeypatch.setattr(state, "client", _ListingClient([tag]))
    assert state.active_pod_image() == tag
    assert state.active_pod_image() == tag

    monkeypatch.setattr(state, "_active_pod_image", None)
    monkeypatch.setattr(state, "client", _ListingClient())
    assert state.active_pod_image() == state.CONTAINER_IMAGE


def test_ensure_pod_image_builds_once_and_normalizes_build_result(monkeypatch):
    tag = pod_image.pod_image_tag(state.CONTAINER_IMAGE)
    client = _ListingClient()
    build_paths = []

    def fake_build(build_client, context, target, progress=False):
        assert progress is True
        assert target == tag
        build_paths.append(Path(context) / "Dockerfile")
        assert build_paths[-1].read_text(encoding="utf-8") == pod_image.dockerfile_text(
            state.CONTAINER_IMAGE
        )
        yield {"stream": "Successfully built test"}
        build_client.tags.append(f"docker.io/library/{target}")

    monkeypatch.setattr(pod_image.Image, "build", staticmethod(fake_build))
    assert pod_image.ensure_pod_image(client, state.CONTAINER_IMAGE) == tag
    assert pod_image.ensure_pod_image(client, state.CONTAINER_IMAGE) == tag
    assert len(build_paths) == 1


def test_ensure_pod_image_reports_build_error_without_selecting_it(monkeypatch):
    tag = pod_image.pod_image_tag(state.CONTAINER_IMAGE)
    client = _ListingClient()

    def failing_build(build_client, context, target, progress=False):
        yield {"error": "simulated build failure"}

    monkeypatch.setattr(pod_image.Image, "build", staticmethod(failing_build))
    assert pod_image.ensure_pod_image(client, state.CONTAINER_IMAGE) is None
    assert not pod_image.image_exists(client, tag)


def test_prepare_pod_image_selects_successful_image(monkeypatch):
    monkeypatch.setattr(state, "_active_pod_image", None)
    monkeypatch.setattr(state, "client", object())
    monkeypatch.setattr(state, "init_docker_client", lambda: None)
    built = []

    def fake_ensure(client, base):
        built.append((client, base))
        return "syna-pod:test"

    monkeypatch.setattr(pod_image, "ensure_pod_image", fake_ensure)
    assert state.prepare_pod_image() == "syna-pod:test"
    assert built and built[0][1] == state.CONTAINER_IMAGE
    assert state.active_pod_image() == "syna-pod:test"


def test_create_container_uses_selected_pod_image(monkeypatch):
    tag = pod_image.pod_image_tag(state.CONTAINER_IMAGE)
    client = _ListingClient([tag])
    monkeypatch.setattr(state, "_active_pod_image", None)
    monkeypatch.setattr(state, "client", client)
    monkeypatch.setattr(pod_init, "run_pod_init_steps", lambda container: {})
    monkeypatch.setattr(
        pod_init, "record_init_results", lambda container, results: None
    )
    monkeypatch.setattr(pod_init, "copy_shared_dir", lambda container: None)
    state.create_container(copy_shared=False)
    assert client.calls[-1][0] == tag


def test_create_container_falls_back_to_base_when_cached_image_fails(monkeypatch):
    tag = pod_image.pod_image_tag(state.CONTAINER_IMAGE)

    class FailingClient:
        def __init__(self):
            self.calls = []

        def run_container(self, image, **kwargs):
            self.calls.append(image)
            if image == tag:
                raise RuntimeError("cached image is unavailable")
            return object()

    client = FailingClient()
    monkeypatch.setattr(state, "_active_pod_image", tag)
    monkeypatch.setattr(state, "client", client)
    monkeypatch.setattr(pod_init, "run_pod_init_steps", lambda container: {})
    monkeypatch.setattr(
        pod_init, "record_init_results", lambda container, results: None
    )
    monkeypatch.setattr(pod_init, "copy_shared_dir", lambda container: None)
    state.create_container(copy_shared=False)
    assert client.calls == [tag, state.CONTAINER_IMAGE]
    assert state._active_pod_image is None


def test_fallback_client_without_image_listing_still_creates_a_pod(monkeypatch):
    class BareClient:
        def __init__(self):
            self.calls = []

        def run_container(self, image, **kwargs):
            self.calls.append((image, kwargs))
            return object()

    client = BareClient()
    monkeypatch.setattr(state, "_active_pod_image", None)
    monkeypatch.setattr(state, "client", client)
    monkeypatch.setattr(pod_init, "run_pod_init_steps", lambda container: {})
    monkeypatch.setattr(
        pod_init, "record_init_results", lambda container, results: None
    )
    monkeypatch.setattr(pod_init, "copy_shared_dir", lambda container: None)
    state.create_container(copy_shared=False)
    assert client.calls[-1][0] == state.CONTAINER_IMAGE


def test_pod_image_module_has_no_side_effect_when_engine_does_not_list(monkeypatch):
    monkeypatch.setattr(state, "_active_pod_image", None)
    monkeypatch.setattr(state, "client", SimpleNamespace())
    assert state.active_pod_image() == state.CONTAINER_IMAGE


def main():
    run_suite(
        [
            test_pod_image_recipe_contains_expected_packages_and_changes_with_base,
            test_image_exists_normalizes_docker_hub_library_tag,
            test_active_image_uses_prebuilt_image_and_falls_back_when_missing,
            test_ensure_pod_image_builds_once_and_normalizes_build_result,
            test_ensure_pod_image_reports_build_error_without_selecting_it,
            test_prepare_pod_image_selects_successful_image,
            test_create_container_uses_selected_pod_image,
            test_create_container_falls_back_to_base_when_cached_image_fails,
            test_fallback_client_without_image_listing_still_creates_a_pod,
            test_pod_image_module_has_no_side_effect_when_engine_does_not_list,
        ]
    )


if __name__ == "__main__":
    main()
