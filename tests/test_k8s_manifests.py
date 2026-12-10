"""Static checks on the Kubernetes manifests in ``deploy/k8s/``.

These parse the YAML the kustomization lists and assert what a running pod
depends on: that it can start (no injected ARXMCP_* variables, every
ARXMCP_* key a Config field), that its probes get past the Host check, that
cluster clients can reach it by Service name, and that the data volume and
NetworkPolicy say what they claim. No cluster is needed. An optional
kubeconform pass validates the schemas when that binary is on PATH.

Whether the pod boots is not provable here; the image was run with the same
environment, read-only root filesystem and Host headers under Docker.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
K8S_DIR = REPO_ROOT / "deploy" / "k8s"

NAMESPACE = "corpus"
#: The local registry every node pulls from.
IMAGE_REPOSITORY = "localhost:5000/corpus-server"
#: Container port the server listens on (src/arxmcp/settings/config.py DEFAULT_BIND_PORT).
SERVER_PORT = 7733
#: NodePort for clients on the host and the tailnet.
HOST_NODEPORT = 30733
#: Namespaces whose pods may call the server.
CLIENT_NAMESPACES = {"formal", "lab", "agents"}
#: The only lab pods that may reach the corpus carry this label. A pod that
#: builds training data never does.
D2_RETRIEVAL_LABEL = ("platform/d2", "retrieval")


def _kustomization() -> dict:
    return yaml.safe_load((K8S_DIR / "kustomization.yaml").read_text(encoding="utf-8"))


def _resource_files() -> list[Path]:
    return [K8S_DIR / name for name in _kustomization()["resources"]]


def _load_docs() -> list[dict]:
    docs: list[dict] = []
    for f in _resource_files():
        for doc in yaml.safe_load_all(f.read_text(encoding="utf-8")):
            if doc is not None:
                doc["__file__"] = f.name
                docs.append(doc)
    return docs


def _all_of_kind(kind: str) -> list[dict]:
    return [d for d in _load_docs() if d.get("kind") == kind]


def _by_kind(kind: str) -> dict:
    matches = _all_of_kind(kind)
    assert len(matches) == 1, f"expected exactly one {kind}, found {len(matches)}"
    return matches[0]


def _pod_spec() -> dict:
    return _by_kind("Deployment")["spec"]["template"]["spec"]


def _containers() -> list[dict]:
    return _pod_spec()["containers"]


def test_kustomization_lists_every_manifest() -> None:
    listed = {p.name for p in _resource_files()}
    on_disk = {p.name for p in K8S_DIR.glob("*.yaml")} - {"kustomization.yaml"}
    assert listed == on_disk
    assert all(p.is_file() for p in _resource_files())


def test_all_manifests_have_required_top_level_keys() -> None:
    cluster_scoped = {"PersistentVolume"}
    for doc in _load_docs():
        where = doc.get("__file__", "?")
        assert doc.get("apiVersion"), f"{where}: missing apiVersion"
        assert doc.get("kind"), f"{where}: missing kind"
        assert doc.get("metadata", {}).get("name"), f"{where}: missing metadata.name"
        if doc["kind"] not in cluster_scoped:
            assert doc["metadata"].get("namespace") == NAMESPACE, (
                f"{where}: {doc['kind']} must be in namespace {NAMESPACE!r}"
            )


def test_namespace_is_left_to_the_cluster() -> None:
    """The cluster creates and closes the corpus namespace; a second owner of
    the same object would fight it on every apply."""
    assert _all_of_kind("Namespace") == []


def test_configmap_required_env_present() -> None:
    data = _by_kind("ConfigMap")["data"]
    # A 0.0.0.0 bind without the unsafe flag stops the server at startup.
    assert data.get("ARXMCP_BIND_HOST") == "0.0.0.0"
    assert data.get("ARXMCP_UNSAFE_NETWORK_BIND") == "1"
    assert data.get("ARXMCP_BOOTSTRAP_MODE") == "1"
    # The model comes from the data volume, never from the network.
    assert data.get("HF_HOME", "").startswith("/app/var/arxmcp/")
    assert data.get("HF_HUB_OFFLINE") == "1"
    # Caches that would land on the read-only root filesystem.
    assert data.get("XDG_CACHE_HOME", "").startswith("/app/var/arxmcp/")
    assert data.get("MPLCONFIGDIR", "").startswith("/tmp/")


def test_configmap_arxmcp_keys_are_real_config_fields() -> None:
    """The server refuses to start on an ARXMCP_* variable it does not read."""
    try:
        from arxmcp.settings import Config
    except Exception as exc:  # pragma: no cover - import-environment dependent
        pytest.skip(f"arxmcp.settings.config not importable here: {exc}")

    field_names = set(Config.model_fields.keys())
    data = _by_kind("ConfigMap")["data"]
    for key in data:
        if key.startswith("ARXMCP_"):
            field = key[len("ARXMCP_") :].lower()
            assert field in field_names, (
                f"ConfigMap sets {key}, but '{field}' is not a Config field"
            )


def test_allowed_hosts_cover_the_cluster_service_names() -> None:
    """Clients in other namespaces call the ClusterIP Service by name; each
    spelling of that name must pass the server's Host check."""
    allowed = json.loads(_by_kind("ConfigMap")["data"]["ARXMCP_ALLOWED_HOSTS"])
    service = next(
        s for s in _all_of_kind("Service") if s["spec"].get("type", "ClusterIP") == "ClusterIP"
    )
    name = service["metadata"]["name"]
    for host in (
        name,
        f"{name}.{NAMESPACE}",
        f"{name}.{NAMESPACE}.svc",
        f"{name}.{NAMESPACE}.svc.cluster.local",
    ):
        assert host in allowed, f"{host} missing from ARXMCP_ALLOWED_HOSTS"


def test_pod_gets_no_injected_service_variables() -> None:
    """Service links would inject variables for every Service in the
    namespace, and one named arxmcp-* yields ARXMCP_* variables, which the
    server rejects at startup."""
    assert _pod_spec().get("enableServiceLinks") is False


def test_image_comes_from_local_registry_with_pinned_tag() -> None:
    for c in _containers():
        repository, _, tag = c["image"].rpartition(":")
        assert repository == IMAGE_REPOSITORY
        assert tag and tag != "latest"
        assert c["imagePullPolicy"] == "IfNotPresent"
    override = {i["name"]: i for i in _kustomization().get("images", [])}
    assert IMAGE_REPOSITORY in override
    assert override[IMAGE_REPOSITORY].get("newTag") not in (None, "", "latest")


def test_deployment_security_context() -> None:
    spec = _pod_spec()
    pod_sc = spec["securityContext"]
    assert pod_sc["runAsNonRoot"] is True
    assert pod_sc["runAsUser"] == 1000
    assert pod_sc["runAsGroup"] == 1000
    assert pod_sc["seccompProfile"]["type"] == "RuntimeDefault"
    assert spec.get("automountServiceAccountToken") is False
    for c in _containers():
        csc = c["securityContext"]
        assert csc["allowPrivilegeEscalation"] is False
        assert csc["readOnlyRootFilesystem"] is True
        assert csc["capabilities"]["drop"] == ["ALL"]


def test_deployment_probes() -> None:
    """Startup and readiness wait on /readyz, liveness on /healthz, and each
    sends a loopback Host: kubelet's default Host, the pod IP, gets 421."""
    for c in _containers():
        budget = c["startupProbe"]["failureThreshold"] * c["startupProbe"]["periodSeconds"]
        assert budget >= 300, f"startupProbe window {budget}s < 300s"
        assert c["startupProbe"]["httpGet"]["path"] == "/readyz"
        assert c["readinessProbe"]["httpGet"]["path"] == "/readyz"
        assert c["livenessProbe"]["httpGet"]["path"] == "/healthz"
        for probe in ("startupProbe", "readinessProbe", "livenessProbe"):
            headers = {
                h["name"].lower(): h["value"]
                for h in c[probe]["httpGet"].get("httpHeaders", [])
            }
            host = headers.get("host", "")
            assert host.split(":")[0] in {"127.0.0.1", "localhost"}, (
                f"{probe} must send a loopback Host header, got {host!r}"
            )


def _quantity_bytes(q: str) -> int:
    units = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30}
    for suffix, factor in units.items():
        if q.endswith(suffix):
            return int(float(q[: -len(suffix)]) * factor)
    return int(q)


def test_deployment_resources_bounded() -> None:
    for c in _containers():
        requests, limits = c["resources"]["requests"], c["resources"]["limits"]
        assert limits.get("cpu") and limits.get("memory")
        assert _quantity_bytes(requests["memory"]) <= _quantity_bytes(limits["memory"])


def test_deployment_writable_paths_only_data_volume_and_tmp() -> None:
    volumes = {v["name"]: v for v in _pod_spec()["volumes"]}
    assert set(volumes) == {"data", "tmp"}
    assert volumes["data"]["persistentVolumeClaim"]["claimName"] == _by_kind(
        "PersistentVolumeClaim"
    )["metadata"]["name"]
    assert "emptyDir" in volumes["tmp"]
    for c in _containers():
        mounts = {m["name"]: m["mountPath"] for m in c["volumeMounts"]}
        assert mounts == {"data": "/app/var/arxmcp", "tmp": "/tmp"}


def test_data_volume_binds_only_its_own_directory() -> None:
    pv = _by_kind("PersistentVolume")
    pvc = _by_kind("PersistentVolumeClaim")
    assert pvc["spec"]["storageClassName"] == ""
    assert pv["spec"]["storageClassName"] == ""
    assert pvc["spec"]["volumeName"] == pv["metadata"]["name"]
    assert pv["spec"]["claimRef"] == {
        "namespace": NAMESPACE,
        "name": pvc["metadata"]["name"],
    }
    assert pv["spec"]["persistentVolumeReclaimPolicy"] == "Retain"
    assert pv["spec"]["hostPath"]["type"] == "Directory"
    assert pvc["spec"]["accessModes"] == ["ReadWriteOnce"]


def test_services() -> None:
    by_type = {s["spec"].get("type", "ClusterIP"): s for s in _all_of_kind("Service")}
    assert set(by_type) == {"ClusterIP", "NodePort"}
    assert by_type["ClusterIP"]["spec"]["ports"][0]["port"] == SERVER_PORT
    node_port = by_type["NodePort"]["spec"]["ports"][0]
    assert node_port["nodePort"] == HOST_NODEPORT
    assert node_port["port"] == SERVER_PORT


def test_networkpolicy_admits_only_client_namespaces() -> None:
    np = _by_kind("NetworkPolicy")
    assert np["spec"]["policyTypes"] == ["Ingress"]
    rules = np["spec"]["ingress"]
    assert len(rules) == 1
    assert [p["port"] for p in rules[0]["ports"]] == [SERVER_PORT]

    admitted: set[str] = set()
    for peer in rules[0]["from"]:
        assert "ipBlock" not in peer
        ns_sel = peer["namespaceSelector"]
        names = set(ns_sel.get("matchLabels", {}).values())
        for expr in ns_sel.get("matchExpressions", []):
            assert expr["key"] == "kubernetes.io/metadata.name"
            assert expr["operator"] == "In"
            names |= set(expr["values"])
        admitted |= names
        if "lab" in names:
            # In the lab only retrieval pods reach the corpus, never a pod
            # that builds training data.
            assert names == {"lab"}
            key, value = D2_RETRIEVAL_LABEL
            assert peer["podSelector"] == {"matchLabels": {key: value}}
    assert admitted == CLIENT_NAMESPACES


def test_no_latest_tags_anywhere() -> None:
    for doc in _load_docs():
        for c in doc.get("spec", {}).get("template", {}).get("spec", {}).get(
            "containers", []
        ):
            assert not str(c.get("image", "")).endswith(":latest"), (
                f"{doc['__file__']}: :latest image tag is banned"
            )


@pytest.mark.skipif(
    shutil.which("kubeconform") is None, reason="kubeconform not on PATH"
)
def test_kubeconform_schema_validation() -> None:
    files = [str(p) for p in _resource_files()]
    result = subprocess.run(
        ["kubeconform", "-strict", "-summary", *files],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"kubeconform failed:\n{result.stdout}\n{result.stderr}"
