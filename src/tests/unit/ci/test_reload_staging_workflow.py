from pathlib import Path

import yaml


WORKFLOWS = Path(__file__).resolve().parents[4] / ".github/workflows"


def test_reload_dispatch_is_staging_only_and_passes_hash_as_data() -> None:
    workflow = yaml.safe_load((WORKFLOWS / "reload-staging.yaml").read_text())
    events = workflow["on"]

    assert set(events) == {"workflow_dispatch"}
    assert events["workflow_dispatch"]["inputs"]["preview_hash"]["required"] is True
    assert workflow["permissions"] == {"contents": "read"}
    assert set(workflow["jobs"]) == {"promote-reload"}
    job = workflow["jobs"]["promote-reload"]
    assert job["environment"] == "staging"
    assert job["if"] == (
        "github.repository == 'prefeitura-rio/app-mcp-server' && github.ref == 'refs/heads/main'"
    )
    runs = [step for step in job["steps"] if "run" in step]
    setup, gate = runs
    assert "--project=rj-superapp-staging" in setup["run"]
    assert gate["run"] == "python3 -m scripts.ci.promote_staging_reload"
    assert gate["env"]["EXPECTED_PREVIEW_HASH"] == "${{ inputs.preview_hash }}"
    assert {
        step["uses"].split("@", 1)[0] for step in job["steps"] if "uses" in step
    } == {
        "actions/checkout",
        "google-github-actions/auth",
        "google-github-actions/setup-gcloud",
        "Infisical/secrets-action",
    }


def test_reload_cannot_replace_a_pending_or_running_normal_deploy() -> None:
    deploy = yaml.safe_load((WORKFLOWS / "deploy-staging.yaml").read_text())
    reload = yaml.safe_load((WORKFLOWS / "reload-staging.yaml").read_text())

    reload_queue = reload["jobs"]["promote-reload"]["concurrency"]
    deploy_queue = deploy["concurrency"]

    assert reload_queue["group"] == deploy_queue["group"]
    for queue in (deploy_queue, reload_queue):
        assert queue["queue"] == "max"
        assert not queue.get("cancel-in-progress", False)
