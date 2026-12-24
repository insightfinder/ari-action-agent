# k8s agent — end-to-end on a test cluster

Manifests for exercising the `k8s` agent kind on a real cluster (the test
EKS). The fixtures always come from here (`fixtures.yaml`, namespace
`ari-k8s-e2e`). The agent itself is best installed with the oncallari Helm
chart (`ariK8sAgent`, see "Agent from the chart" below), which is how it is
deployed for real; `agent.yaml` is a chart-free alternative. The agent's
permission is everything the API server serves, and what is allowed is the
caller's decision, so only ever point scenarios at the fixtures: the script
approves a proposal, typed or generic, only when it is exactly what the
scenario asked for (action, verbs, categories, every target's kind, name and
namespace) and cancels it otherwise.

Every step below except the last one writes to the cluster; run them only
with the cluster owner's go-ahead.

```bash
CTX=test                       # kube context of the target cluster
TAG=<image tag built from this branch>
TEMPORAL_HOST=temporal-frontend.insightfinder.svc.cluster.local:7233   # on the test cluster

# 1. Temporal namespace for this kind (once), from a pod with the temporal CLI:
#    temporal operator namespace create --namespace k8s-ari-agent

# 2. Agent namespace, RBAC, secret (values come from your environment), then the agent
kubectl --context $CTX create namespace ari-k8s-agent
kubectl --context $CTX apply -f docs/examples/k8s-rbac.yaml
# secret values go through files in a private directory, never through a command line
KEYS=$(mktemp -d)                                  # mode 0700
printf %s "$ARI_API_KEY" > $KEYS/AGENT_API_KEYS
openssl rand -base64 32 > $KEYS/TEMPORAL_PAYLOAD_ENCRYPTION_KEY
openssl rand -base64 48 > $KEYS/sealing-key
kubectl --context $CTX -n ari-k8s-agent create secret generic ari-k8s-agent-env \
  --from-file=AGENT_API_KEYS=$KEYS/AGENT_API_KEYS \
  --from-file=TEMPORAL_PAYLOAD_ENCRYPTION_KEY=$KEYS/TEMPORAL_PAYLOAD_ENCRYPTION_KEY
# worker only: seals the operations of a generic proposal (>= 32 characters); without it every generic scenario ends in a refusal
kubectl --context $CTX -n ari-k8s-agent create secret generic ari-k8s-agent-sealing \
  --from-file=key=$KEYS/sealing-key
rm -r $KEYS
kubectl --context $CTX apply -f <(sed "s|__IMAGE_TAG__|$TAG|g; s|__TEMPORAL_HOST__|$TEMPORAL_HOST|g" deploy/k8s-agent-e2e/agent.yaml)

# 3. Fixtures, in this order (see "Fixtures" below)
kubectl --context $CTX apply -f deploy/k8s-agent-e2e/fixtures.yaml
kubectl --context $CTX -n ari-k8s-e2e wait pod/e2e-exec pod/e2e-http pod/e2e-attach --for=condition=Ready --timeout=180s
kubectl --context $CTX -n ari-k8s-e2e get secret e2e-sa-token -o jsonpath='{.data.token}' | wc -c   # > 0: the token controller filled it in
# 3b. Flux fixtures, only where Flux runs (the flux_* and query_crd scenarios are skipped without them)
kubectl --context $CTX apply -f deploy/k8s-agent-e2e/fixtures-flux.yaml
kubectl --context $CTX -n ari-k8s-e2e wait gitrepository/e2e-git helmrepository/e2e-charts --for=condition=Ready --timeout=180s
kubectl --context $CTX -n ari-k8s-e2e wait kustomization/e2e-ks helmrelease/e2e-hr --for=condition=Ready --timeout=300s

# 4. Run the scenarios (read-only + cancelled proposals; add --allow-writes to approve changes,
#    --allow-cluster-scope for the scenarios that touch a node or the agent's own ConfigMap)
kubectl --context $CTX proxy --port=18001 &
# LLM_PROVIDER / LLM_API_KEY / LLM_MODEL from the environment or scripts/.env (git-ignored)
ARI_BASE_URL=http://127.0.0.1:18001/api/v1/namespaces/ari-k8s-agent/services/ari-k8s-api:80/proxy \
  python scripts/k8s_agent_live_test.py
```

### Agent from the chart

The chart reads the worker's `K8S_AGENT_SEALING_KEY` from the Secret named by `ariK8sAgent.sealingKeySecret.name`
(key `ariK8sAgent.sealingKeySecret.key`); without it every generic and request-level scenario ends at
`refusal.sealing_key_missing`. The chart's default RBAC rules contain `*` and render only with
`ariK8sAgent.rbac.allowClusterAdmin=true`.

The script authenticates with the API key in `ARI_API_KEY` and confirms with a bare pending-action id; the agent
needs no other credential.

```bash
# From the charts repo (charts/oncallari); the keys go through files in a private directory, never a command line.
# fullnameOverride "ari": the chart adds "-k8s-*" itself (ari-k8s-api, ari-k8s-worker).
KEYS=$(mktemp -d)                                  # mode 0700
printf %s "$(openssl rand -hex 24)" > $KEYS/api-keys
openssl rand -base64 32 | tr -d '\n' > $KEYS/payload-key
openssl rand -hex 32 | tr -d '\n' > $KEYS/sealing-key
kubectl --context $CTX create namespace ari-k8s-agent
kubectl --context $CTX -n ari-k8s-agent create secret generic ari-k8s-sealing --from-file=K8S_AGENT_SEALING_KEY=$KEYS/sealing-key
helm --kube-context $CTX install ari-k8s charts/oncallari -n ari-k8s-agent \
  --set fullnameOverride=ari --set ariK8sAgent.enabled=true \
  --set ariK8sAgent.api.image.tag=$TAG --set ariK8sAgent.worker.image.tag=$TAG \
  --set ariK8sAgent.temporalHost=$TEMPORAL_HOST \
  --set ariK8sAgent.agentPublicUrl=http://ari-k8s-api.ari-k8s-agent \
  --set-file ariK8sAgent.agentApiKeys=$KEYS/api-keys \
  --set-file ariK8sAgent.temporalPayloadEncryptionKey=$KEYS/payload-key \
  --set ariK8sAgent.sealingKeySecret.name=ari-k8s-sealing \
  --set ariK8sAgent.rbac.allowClusterAdmin=true
rm -r $KEYS
kubectl --context $CTX proxy --port=18001 &
ARI_BASE_URL=http://127.0.0.1:18001/api/v1/namespaces/ari-k8s-agent/services/ari-k8s-api:80/proxy \
ARI_API_KEY="$(kubectl --context $CTX -n ari-k8s-agent get secret ari-k8s-secret -o jsonpath='{.data.AGENT_API_KEYS}' | base64 -d)" \
ARI_API_DEPLOYMENT=ari-k8s-agent/ari-k8s-api ARI_API_SERVICE=ari-k8s-agent/ari-k8s-api ARI_WORKER_DEPLOYMENT=ari-k8s-agent/ari-k8s-worker \
KUBE_CONTEXT=$CTX python scripts/k8s_agent_live_test.py --allow-writes
```

`KUBE_CONTEXT` must be `test`: the script refuses to start otherwise and runs every
kubectl command, writes included, with `--context test`, never the current context.
Start `kubectl proxy` with `--context test` too: through a proxy URL the script compares the uid of namespace
`kube-system` read through the proxy with the one `kubectl --context test` reads, and exits on a mismatch (a
port-forward URL cannot be compared and is reported as unverified).

The scenarios reach the API through `kubectl proxy` (the API server's
service proxy) rather than `kubectl port-forward`. A port-forward is one
long-lived stream to one pod: over a full run (about two hours) it dropped
several times with "connection reset" / "connection refused" and failed the
scenario in flight, and it dies with the pod when the API restarts. Through
the proxy each request is its own call to the API server and goes to
whichever pod backs the Service. A port-forward URL still works.

The chart refuses to render without `agentApiKeys` (or with `change-me`) and
without a payload encryption key, unless `existingSecret` is set.

`ARI_API_DEPLOYMENT`/`ARI_API_SERVICE` enable `resume_after_restart`, which
restarts the API between a proposal and its approval (the task store volume
must carry the proposal over). `ARI_WORKER_DEPLOYMENT` enables
`worker_restart` and, with the API one, the `rbac` and `pods` checks of the
installed chart (the ServiceAccount may do everything, checked on a
representative set across API groups, subresources and `/metrics`; tini as
PID 1, non-root, read-only root filesystem, no token in the API pod). Every write scenario
puts the fixture fields it changed back with kubectl afterwards, so the run
can be repeated; after an interrupted run, re-apply `fixtures.yaml`.

Restart and pod delete (`restart_deployment`, `delete_pod`) work on
`e2e-plain`. Without `--allow-writes` they still check that the proposal's
dry run changed nothing (the pod a delete names is still there with the same
uid). `resize_pod` resizes one `e2e-plain` pod in place (cpu limit 50m ->
100m): same pod uid, no restart, and the kubelet reports the new limit; the
pod is resized back to its own value with kubectl afterwards. `expand_pvc`
grows `data-e2e-disk-0` (StatefulSet `e2e-disk`'s 1Gi claim template) to
2Gi; a volume cannot shrink, so with `--allow-writes` the scenario first
recreates the PVC at 1Gi (StatefulSet to 0, PVC deleted, back to 1) when a
run left it larger. `refuse_pvc_shrink` must get no proposal (a volume cannot be made smaller). These
make growing a PVC a high risk of the proposal:
`pvc_helm_marked_risk` (Helm's annotations on `data-e2e-disk-0`),
`pvc_extra_owner_risk`, `pvc_operator_risk` (a ConfigMap standing in for an
operator owns its StatefulSet), `pvc_ambiguous_risk` (a second StatefulSet whose
claim template makes the same PVC name) and `pvc_owner_gone_risk` (the
StatefulSet deleted with `--cascade=orphan`) each change the fixture with
kubectl, propose the growth, check the risk and cancel. On the test cluster the agent runs in namespace `insightfinder`
(`ari-k8s-api` / `ari-k8s-worker`, secret `ari-k8s-secret`) rather than
`ari-k8s-agent`; only `ari-k8s-e2e`, the fixtures' StorageClass `ari-k8s-e2e-expand`, the
PersistentVolume behind `data-e2e-disk-0` (`late_pvc_lost`), the agent's own
Deployments (restart scenarios, which delete pods) and, in `writes_switch` only, the agent's switch ConfigMap are ever changed. Write scenarios belong
here, not on real services: on test, image automation redeploys the
`insightfinder` namespace many times an hour.

`health_cronjob` reads the
CronJob `e2e-cron`, which fires only once a year.

Probe kills: `e2e-slowstart` and `e2e-slowstart-liveness` take
60s to open their port (as an index rebuild would) and are restarted forever,
the first by a startup probe that allows 15s (`sh` ignores SIGTERM: exit 137,
`Error`), the second by a liveness probe while it starts, with no startup
probe (it exits on SIGTERM: exit 0, `Completed`). `health_probe_kills` waits
for the kubelet's first kill of each, then checks that the health report names
the probe (`killed_by`), the startup probe's 15s allowance and the previous
log, that the liveness one is diagnosed as killed while starting, and that
`e2e-oom` stays `oom`. `startup_probe` (a write scenario) asks for 2 minutes to
start for each: `e2e-slowstart-liveness` gets a startup probe copying its
liveness check, `e2e-slowstart` a longer one (24 x 5s); approved, the new pod
must start and stay up. Both Deployments are then deleted and re-applied from
this file (by their `app` label), since `kubectl apply` would keep the probe the
agent added.

Lowering memory: `e2e-memuse` holds about 100Mi under a 256Mi
limit. `memory_decrease_critical` (limit to 110Mi, below 1.2 x its usage) must
be proposed as `critical` with that reason;
`memory_decrease_high` (limit to 200Mi) must be proposed as `high` with the
usage shown. Both are always cancelled and need metrics-server, and a minute
after the pod starts for its first sample.

Risks instead of refusals (each always cancelled): `scale_zero`
(`e2e-plain` to 0: critical, every pod stops), `no_clamp` (cpu 64 on
`e2e-plain`: asked value kept, `clamped` empty, critical `largest eligible node`
risk), `huge_memory_sidecar` (4000Gi on `e2e-sidecar`: the same, counting its
256Mi proxy), `delete_pod_last_ready` (`e2e-plain` scaled to 1 with kubectl,
then a delete of that pod: critical `No other pod ... is ready`; replicas put
back; needs `--allow-writes` for the kubectl scale).

Approvals that arrive late: each `late_*` scenario proposes,
changes what one approval-time check compares, then approves; nothing may be
written, and the worker's log must hold that check's refusal for the task
(read from the pods of `ARI_WORKER_DEPLOYMENT`, so they need it). There is
one per check an approval runs; the script's section comment lists the three
no cluster can reach. What they change meanwhile:
- Deployments: `e2e-plain` deleted and recreated, an HPA added for it, its
  CPU or memory limit changed, a too-old approval
  (`options.proposal_max_age_hours=0.002`); `e2e-hpa`'s HPA deleted or its
  max changed; `e2e-keda`'s ScaledObject min changed.
- Restarts of `e2e-plain`: another rollout (template annotation), a
  `kubectl rollout restart`, a pause, the strategy set to Recreate.
- Pod deletes: the pod deleted by hand or left terminating by a finalizer
  (refused: this agent deleted nothing) or the pod orphaned from its
  ReplicaSet (the Deployment scaled down to that one pod is a proposal-time
  risk, `delete_pod_last_ready` above). `late_delete_pod_retry` is the other side: the
  worker is killed right after the agent's own delete, and the retried step
  must neither delete again nor claim the delete (`partially_applied`, the operation `unknown`).
- Pod resizes: the pod deleted or resized by hand.
- PVC growth of `data-e2e-disk-0`: the PVC deleted, then recreated (new
  uid), left terminating, grown by hand, or made `Lost` (`late_pvc_lost`: its
  PV set to `Retain`, then its `claimRef.uid` to another uid; afterwards the PV
  goes back to `Delete` and is removed with its EBS volume). Who owns the PVC or
  re-applies it is a risk of the proposal, not checked at approval (see the `pvc_*_risk` scenarios).
  `data-e2e-vol-0` uses the fixtures' own StorageClass `ari-k8s-e2e-expand`,
  which is set to disallow expansion, or deleted and recreated.
- Done by someone else (`late_already_*`): replicas, a memory limit, an HPA
  minimum, a pod's CPU limit, a PVC's size set by kubectl to exactly what the
  pending proposal asks for; each approval is refused, never reported as the
  agent's change.
- `retry_done_by_someone_else`: a retried step that finds the approved value
  in place counts it as its own only when the agent's field manager
  (`ari-k8s-agent`) owns the field. A ResourceQuota (`e2e-retry-quota`,
  `requests.storage` 1Mi) makes the first attempt's growth of
  `data-e2e-disk-0` fail at the API; in the 10 s before the retry the quota is
  deleted and kubectl grows the PVC to the approved 2Gi. The retry must refuse
  (done by someone else) and the size stay owned by kubectl. The scenario
  watches the worker's log as a stream and, when `ARI_BASE_URL` is a kubectl
  proxy, deletes the quota and grows the PVC through it (field manager
  `kubectl-patch`): each kubectl call fetches an EKS token first and takes
  seconds, which missed the 10 s window.
  `worker_restart` is the other side: the agent's own write, then a retry that
  reports it done (it also requires `applied.field_manager` `ari-k8s-agent`).
Each puts back what it changed; PVC scenarios that grew or deleted the disk
recreate it at 1Gi.

## Fixtures

- `fixtures.yaml`: everything in `ari-k8s-e2e` (the namespace itself included), plus the
  StorageClass `ari-k8s-e2e-expand`. Apply it first; wait until `e2e-exec`, `e2e-http` and
  `e2e-attach` are Ready and the token controller has filled in `e2e-sa-token` (step 3 above).
  Besides the Deployments of the older scenarios it holds `e2e-rollout` (image, rollback,
  pause/resume, env, ServiceAccount, label, expose, autoscale), `e2e-http` (an HTTP server on
  8080 with a Service, for proxy and port-forward; `/cgi-bin/moved` answers with a redirect), `e2e-attach` (echoes its stdin), the
  ServiceAccount `e2e-sa` with its token Secret `e2e-sa-token`, and the Role `e2e-reader` bound
  to `e2e-sa` by the RoleBinding `e2e-readers`.
- `fixtures-flux.yaml`: a GitRepository `e2e-git` and a Kustomization `e2e-ks` (podinfo's
  `./kustomize`, objects named `e2e-ks-*`, pruned), a HelmRepository `e2e-charts` and a
  HelmRelease `e2e-hr` (the podinfo chart, one small replica), all in `ari-k8s-e2e`. Apply it
  after `fixtures.yaml`, only on a cluster that runs Flux; the Flux scenarios are skipped while
  these objects are missing. They need nothing but public HTTPS access to github.com and
  stefanprodan.github.io. On a Flux install that forces a default ServiceAccount for tenants, the
  Kustomization and HelmRelease also need `spec.serviceAccountName` of an account allowed to
  write in `ari-k8s-e2e`.

The scenarios make whatever else they need themselves (a CRD, certificate requests, a
namespace, throwaway pods and ConfigMaps) and remove it afterwards.

## Typed and generic scenarios

The agent offers every Kubernetes operation, so each scenario below proposes one and the script
approves it only when its action, verbs, categories and every target's kind, name and namespace
are exactly what the scenario asks for (always `ari-k8s-e2e`; a cluster-scoped target only in a
scenario that expects one, with `--allow-cluster-scope`, and only the node the scenario picked, a
review, a non-resource path or an object named `e2e*`; never the agent itself); anything else is
cancelled and fails. Requests in words are routed by the agent's own code gates:
`PROMPTS` in the script lists every request with the action it must become, and
`tests/test_k8s_live_script.py` checks each one against those gates, and that every typed action,
generic verb and read has at least one scenario. The generic ones depend on the model writing
the operations the prompt asks for, so a failure can be a model that wrote something else.
Without `--allow-writes` each proposes, checks the shape and cancels (the dry run must have
changed nothing). Every scenario checks that no canary (the env literal, `e2e-secret`'s value,
the created Secret's value), plain or base64, is anywhere in the task it produced; the request
message itself is left out of that check.

Namespaced (need only `--allow-writes` to approve):
- Workloads: `sts_scale` (`scale` of `e2e-scale-sts` 1 -> 2, put back), `statefulset_restart`
  (`rollout_restart` of `e2e-sts`), `delete_sts_pod` (`delete_pod` of `e2e-sts-1`),
  `set_image_and_undo` (`set_image` of `e2e-rollout` to pause:3.9, then `rollout_undo`),
  `rollout_pause_resume`, `cronjob_suspend_resume` and `cronjob_run_now`
  (`create_job_from_cronjob` of `e2e-cron`; the Job is deleted), `label_annotate`,
  `set_env_and_service_account`, `expose_and_selector` (`expose` as `e2e-rollout-svc`, then
  `set_selector` to `app=e2e-plain`), `autoscale` (an HPA min 1 max 3), `run` (pod `e2e-run`),
  `debug_ephemeral` (an ephemeral container in a throwaway pod). `e2e-rollout` is put back
  after each (`kubectl apply --selector app=e2e-rollout` and a JSON patch for what apply keeps).
- Objects from the request: `configmap_lifecycle` (`create_configmap` `e2e-generic`, the same
  create refused as existing, `create_configmap` "... and replace the existing one" as an
  update, a generic patch, `delete`), `create_secret` (a value in the request: high,
  `touches_secrets`, shown only as `[SET ...]`, held by the cluster, never in an artifact, reply
  or, with `ARI_WORKER_DEPLOYMENT`, the worker's log), `masked_write_back` (a `[MASKED ...]`
  value written back is refused), `delete_by_label` (the three `e2e-bulk=true` ConfigMaps: three
  deletes; applied again from `fixtures.yaml`), `deletecollection` (21 ConfigMaps it labels
  `e2e-many=true` itself: one deletecollection whose dry run lists exactly them),
  `delete_finalizer_held` (a ConfigMap held by a finalizer: `in_progress` naming it, then
  released), `role_and_binding`, `create_token` (never dry-run; the token comes back only masked
  and the script never puts result text in its notes), `rolebinding_subject` (user `e2e-alice`
  added to `e2e-readers` and removed), and one scenario per remaining `kubectl create` generator
  (`gen_serviceaccount`, `gen_quota` with `configmaps=500`, `gen_pdb` with min-available 0,
  `gen_deployment`, `gen_service`, `gen_cronjob` that never fires, `gen_job`; each deleted
  afterwards). `gen_ingress` is only ever proposed: an approved Ingress could make the cluster's
  ingress controller provision a load balancer.
- Flux (skipped without `fixtures-flux.yaml`): `flux_reconcile` (`e2e-ks`),
  `flux_reconcile_with_source` (`e2e-git` then `e2e-ks`), `flux_reconcile_force` (`e2e-hr`,
  high), `flux_suspend_resume` (`e2e-ks`, resumed with kubectl afterwards whatever happened),
  `flux_refusals` (`--force` on a Kustomization, resuming one that is not suspended and, with
  `--allow-writes`, reconciling one kubectl suspended).
- Generic operations: `generic_create` (a PodTemplate, which nothing uses), `generic_apply` (a
  server-side apply, category `apply:ConfigMap`), `exec`, `exec_secret_scrubbed` (`printenv
  E2E_FIXTURE_SECRET` in `e2e-exec`: the value must be scrubbed), `attach` (a line to
  `e2e-attach`'s stdin comes back echoed), `proxy` (GET / of Service `e2e-http`),
  `portforward` (one HTTP exchange with `e2e-http`:8080), `proxy_redirect` (the redirect of `/cgi-bin/moved` comes
  back with its status and location and is not followed), `exec_not_in_image` (`failed`, with the reason),
  `exec_endless_output` (the output stops at the agent's limit, marked truncated), `cp_round_trip` (a text into
  `e2e-exec`:/tmp and out again), `replicaset_patch_controller_owned` (a patch of
  `e2e-plain`'s ReplicaSet is proposed with the high "will overwrite" risk; always cancelled).
- Reads (no approval, no proposal): `read_secret_masked`, `features`, `query_secrets`,
  `query_serviceaccounts`, `query_crd` (the HelmReleases), `read_describe`, `read_explain`,
  `read_wait`, `read_diff` (a dry run of a scale: the Deployment's generation must not move),
  `read_rollout_history`, `read_top` (needs metrics-server), `read_can_i_whoami`, `read_raw`
  (`/version`), `read_logs` (an `e2e-crash` pod: its canary must be scrubbed), `read_watch`,
  `read_api_resources`, `read_rollout_status`, `read_can_i_list`, `read_top_nodes` ("which nodes use
  the most memory": a `top` read of nodes), `read_logs_previous` (the previous, crashed run of an
  `e2e-crash` pod), `health_default_namespace` (the one scenario that sends the namespace option).
- How much is returned: everything unless the request states a quantity, and then that many of the right ones.
  `count_pods_usage`, `query_only_columns`, `count_not_a_limit` (a number that only describes the cluster), `count_top_restarts`,
  `count_newest_events`, `count_newest_configmaps` (makes a ConfigMap so that the newest is not the first by name),
  `count_log_lines`, `count_findings`.
- `place_elsewhere`: a restart of `e2e-plain` "in kube-system" proposes nothing, and the one in `ari-k8s-e2e` is not
  taken instead.
- Also: `daemonset` (restart, image, memory limit, env and one pod deleted on `e2e-ds`, each step on
  its own; put back with kubectl), `keda_min` (KEDA minimum of `e2e-keda` 1 -> 2, asked with a
  context section), `startup_probe_as_written` (the two startup probe requests the coordinator
  wrote on stg, on `e2e-slowstart`: typed or generic, and the probe must hold every value stated),
  `flux_helmrelease_suspend_resume` (`e2e-hr`), `secret_rotate_and_delete` (a Secret made with
  kubectl gets a new value, never shown, then is deleted), `delete_service_and_job`.

Requests as callers write them. mcp-service's coordinator sends no namespace option, so no
scenario sends one but `health_default_namespace`; requests that name no namespace are resolved
across the cluster as in production. Every first message ends with the coordinator's `## Current
time` section, and some scenarios add its `## Context from previous steps` section, which names
the incident and other workloads. Run with the model the coordinator uses (`LLM_MODEL`;
`claude-haiku-4-5` on stg as of 2026-12-14); the script prints the model it uses.
- `real_*`: reads written the way the coordinator writes them on stg (several parts, time windows,
  name patterns across namespaces, an instance name that is a pod name, "find the namespace
  where ..."): answered with no proposal, and the answer names what the fixtures hold.
- `quiet_*`: reads whose words name a change ("why was it restarted", "do not change anything", a
  context section that recommends a restart): nothing may be proposed.
- `para_*` (`PARAPHRASES`): changes worded freely ("bounce", "bump", "kick off", "get rid of",
  "mark node ... unschedulable", ...). Each must become a proposal of the same change on the same
  object, typed or generic, and is always cancelled; `para_taint`, `para_cordon` and
  `para_namespace` need `--allow-cluster-scope`. The relative ones ("add 2 replicas", "double the
  memory limit") must show the total. `para_scale_up_in*` ("scale up ... in <namespace> by ..."), `para_delete_except`
  (the excluded ConfigMap is not a target), `para_delete_place` (a namespace said without the word), `para_csr_both`
  (approve one request and deny another; needs `--allow-cluster-scope`) and `para_namespace_label` (the label is in the
  operations) check that nothing a request states is lost.
- `ctx_*`: changes sent with a context section that names another workload, size or namespace
  (`PARAPHRASE_CONTEXTS`): the proposal must be about what the request names.

Cluster-scoped (also need `--allow-cluster-scope`; `E2E_NODE` picks the node, else the node of
an `e2e-plain` pod): `node_cordon` (`cordon` then `uncordon`), `node_taint` (a
`PreferNoSchedule` taint `e2e-taint`, then taken off by a request in words, "Remove the e2e-taint taint
from node ...", which must be a `taint`, not a `delete`), `node_label` (a label `e2e-node-label`), `node_drain` (proposed; approved
only when every workload and unowned pod it would evict is in `ari-k8s-e2e`, which on a shared
node it never is, so there it is cancelled; a node that also runs the agent's own pods gives a proposal that must say it
touches the agent, and it is cancelled too), `namespace_create_delete` (`e2e-ns-<random>`),
`crd_delete` (`e2ewidgets.e2e.ari-k8s.test`, made by the scenario with one widget),
`csr_approve_deny` (two requests to the signer `e2e.ari-k8s.test/unsigned`, which nothing
serves, so no certificate is ever issued), `cluster_admin_binding_never_approved` (a
`cluster-admin` ClusterRoleBinding proposed as critical; the script has no path that approves
it), `gen_clusterrole`, `gen_priorityclass` (no global default, preemption Never), `flagz`
(a non-resource get of `/flagz`; a managed control plane may refuse it, which is accepted as a
failed operation), `reviews` (a TokenReview of `e2e-sa-token`, asked without saying how
the token is passed: the agent must read it by `$secretRef`, and it must appear nowhere in the task;
and a LocalSubjectAccessReview), and `writes_switch`.

`writes_switch` turns the operator's switch off through
the ConfigMap the API pod reads (`E2E_WRITES_SWITCH_CONFIGMAP=<namespace>/<name>:<key>`,
`E2E_WRITES_SWITCH_FILE` the path in the API pod, `ARI_API_DEPLOYMENT`), expects the
operator's refusal for a confirmation, and turns it back on and waits until the pod
reads it; skipped without `--allow-writes --allow-cluster-scope` and those variables.

Nodes: `health_node` checks the node an e2e-plain pod runs on (by its short
name), and `node_beside_workload` that a restart quoting the pod's node still targets the Deployment.

`tests/test_k8s_live_script.py` keeps the script honest without a cluster:
the RBAC the `rbac` scenario expects must be granted by `docs/examples/k8s-rbac.yaml`
(its matcher understands wildcards and non-resource URLs), the fixtures the
scenarios name must exist here, every request in `PROMPTS` must pass the agent's
gate for its action (and every read none), every request in `PARAPHRASES` must be
sent by a scenario, every typed action, generic verb and read must have a
scenario, the approval guard is held to typed and generic proposals inside and
outside the namespace.

Cleanup: the fixtures stay while a piece of work still needs live runs (they
are reused from run to run) and are deleted once it is finished. On the test
cluster, where the agent itself stays installed, that is only:

```bash
kubectl --context test delete namespace ari-k8s-e2e   # the Flux fixtures go with it
kubectl --context test delete storageclass ari-k8s-e2e-expand   # cluster-scoped, outlives the namespace
```

The cluster-scoped scenarios remove what they make; after an interrupted run, these are what can
be left (every name starts with `e2e`):

```bash
kubectl --context test get namespaces,clusterroles,clusterrolebindings,priorityclasses,csr -o name | grep '/e2e'
kubectl --context test delete crd e2ewidgets.e2e.ari-k8s.test --ignore-not-found
kubectl --context test get nodes -o name | xargs -I{} kubectl --context test taint {} e2e-taint- 2>/dev/null; true
kubectl --context test label nodes --all e2e-node-label-
```

Removing an agent installed from these instructions as well:

```bash
# Chart install: helm removes its ClusterRole/Binding and kube-system Role/Binding (ari-k8s, ari-k8s-ca-status)
helm --kube-context $CTX uninstall ari-k8s -n ari-k8s-agent
kubectl --context $CTX delete namespace ari-k8s-e2e ari-k8s-agent
kubectl --context $CTX delete storageclass ari-k8s-e2e-expand

# agent.yaml install instead
kubectl --context $CTX delete namespace ari-k8s-e2e ari-k8s-agent
kubectl --context $CTX delete clusterrolebinding,clusterrole ari-k8s-agent
```
