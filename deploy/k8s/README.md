# corpus on a single-node Kubernetes cluster

A kustomize base that runs the image built from
[`../Dockerfile.server`](../Dockerfile.server) as an always-on service in the
`corpus` namespace of a single Linux node. It works on k3s and on kind; what
differs between them is the cluster's own configuration, listed below. An
overlay outside this repository deploys it.

## Files

| File | Purpose |
|---|---|
| `kustomization.yaml` | lists the manifests; maps the image to the local registry |
| `configmap.yaml` | server environment: bind, allowed Host names, offline model cache |
| `volume.yaml` | static hostPath PersistentVolume at `/srv/platform/corpus` (an overlay may move it) and its claim |
| `deployment.yaml` | one replica, read-only root, three probes, 3Gi request / 4Gi limit; meets Pod Security `restricted` |
| `service.yaml` | ClusterIP `corpus-server:7733` for the cluster; NodePort `30733` for the host |
| `networkpolicy.yaml` | ingress on 7733 from `formal` and `agents`, and from `lab` pods labelled `platform/d2: retrieval` |
| `scripts/push-image.sh` | builds the image and pushes `localhost:5000/corpus-server:git-<sha>` |

## What the cluster must provide

- **A registry at `localhost:5000`** that the node's container runtime pulls
  from over plain HTTP. On k3s, a mirror for `localhost:5000` in
  `/etc/rancher/k3s/registries.yaml`; on kind, a registry container on the
  kind network and a containerd `hosts.toml` for `localhost:5000`.
- **The data directory `/srv/platform/corpus`** on the node, owned by UID 1000
  and seeded before the first start (below). On kind, map it into the node
  container with `extraMounts`.
- **NodePorts confined to loopback.** On k3s, start the server with
  `--kube-proxy-arg=nodeport-addresses=127.0.0.0/8`, and disable `traefik` and
  `servicelb`, which bind every host address. On kind, map node port `30733`
  with an `extraPortMappings` entry whose `listenAddress` is `127.0.0.1`.
- **A NetworkPolicy controller.** k3s has one built in; kind needs a release
  whose kindnet enforces policy.
- **The `corpus` namespace**, and the `formal`, `lab` and `agents` namespaces
  whose pods call the server. The cluster owns them; this base creates none.
  In `lab`, only pods labelled `platform/d2: retrieval` are admitted: paper
  text is for retrieval and held-out tests, never training data, and a pod
  that builds training data never carries the label. If the cluster closes
  namespaces by default, its own rules must allow the same peers.

## Seeding the data directory

The directory holds what the server's `var/arxmcp` holds, plus the model:

```
/srv/platform/corpus/
  cache/notebooks.db
  notebooks/<slug>/lancedb/        the corpus to serve
  hf-cache/hub/models--BAAI--bge-m3/   BGE-M3 at the pinned commit
```

`HF_HUB_OFFLINE=1` is set, so a missing model fails startup instead of
downloading 2.3 GB. The first start upgrades `cache/notebooks.db` in place,
so seed from a copy, never from a tree another process is using.

## Deploying

```sh
deploy/k8s/scripts/push-image.sh       # prints the tag to pin
```

In the overlay, pin that tag and choose the corpus:

```yaml
resources:
  - <relative path to corpus>/deploy/k8s
images:
  - name: localhost:5000/corpus-server
    newTag: git-<sha>
patches:
  - target: {kind: ConfigMap, name: corpus-server-env}
    patch: |
      - op: add
        path: /data/ARXMCP_NOTEBOOK
        value: <slug>
```

From the host the server answers on `http://127.0.0.1:30733/mcp/`; from the
cluster on `http://corpus-server.corpus.svc:7733/mcp/`.

## Constraints baked in

- The server checks the `Host` header on every route. The probes send
  `Host: 127.0.0.1:7733`, because kubelet's default is the pod IP, and the
  Service's DNS names are in `ARXMCP_ALLOWED_HOSTS`.
- `enableServiceLinks: false`: otherwise Kubernetes injects variables for
  every Service in the namespace. The server reads none of them, and a Service
  whose name starts with `arxmcp-` yields `ARXMCP_*` variables, on which the
  server refuses to start.
- `tests/test_k8s_manifests.py` checks these invariants without a cluster.
