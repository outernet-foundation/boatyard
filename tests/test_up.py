from boatyard.models.values_file import ValuesFile
from boatyard.resolve import BundleProject
from boatyard.verbs.up import CONFIG_SHA_LABEL, render_override_document


def test_render_override_document_stamps_config_shas() -> None:
    bundle = BundleProject(
        entry_name="core",
        project_name="demo-core",
        bundle_path=None,
        pinned_reference=None,
        services=["loki", "api"],
        routes=[],
        effective_ports=[],
        container_names=[],
        held_services=[],
        declared_ports={},
        listeners={},
        replica_markers={},
        config_shas={"loki": "abc123"},
    )

    document = render_override_document("demo-shared", bundle, ValuesFile(), {}, {})

    assert f"{CONFIG_SHA_LABEL}: abc123" in document
    assert CONFIG_SHA_LABEL not in document.split("  api:")[1]
