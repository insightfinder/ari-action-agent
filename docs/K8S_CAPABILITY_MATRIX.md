# Kubernetes capability matrix of the ARI k8s agent

Every kubectl command and subcommand of a current kubectl (1.3x), and every class of operation the Kubernetes API
offers, with how the agent supports it. The agent offers every operation; what
is allowed is decided by its caller (mcp-service) from the facts each proposal carries; the human approval step
stays (reads run directly, changes go propose -> human approval -> apply); Secret values are always masked and
nothing sensitive leaks through any path.

This file is checked by `tests/test_k8s_capability_matrix.py`: it parses the table below, checks that each row's
request shape is accepted by the agent's own code (`operations.normalize` for an operation, `kube_read` for a read,
the generic route for a typed row) and that a typed row names registered actions, that every cited test exists, that every kubectl top-level
command has a row, and that the counts below match the table. Change the table and the test together. Typed action
names follow kubectl's word order, checked against the list in the test.

## How to read it

- **Support**
  - `read`: a read of `read_resources` (`kube_read` verbs: get, list, logs, watch, raw, api-resources, describe,
    explain, wait, rollout-status, diff, top, rollout-history, can-i, can-i-list, whoami, features). Runs at once, no approval.
  - `generic`: one or more generic operations (`kube_operations`: create, update, patch incl. server-side apply,
    delete, deletecollection, exec, attach, proxy, portforward, cp lowered to exec, and get of a non-resource path). Proposed, dry-run where the
    dry run is known to be one, approved by a person, then applied and verified.
  - `typed`: a typed action registered in `k8s_agent.actions.ACTIONS` (the matrix test checks that it is). The typed
    action is what a request in words gets; the generic route in the same row also works (an explicit operation, or a
    target the typed action does not take) and is what the matrix test checks the shape of.
  - `client-side`: work of the kubectl (or Helm, Flux CLI) client on the caller's machine with no API operation of its
    own; what the agent offers instead is in the notes.
  - `not supported`: not offered, with the exact reason.
- **Approval**: `no` for reads, `yes` for every change and every connect verb, `n/a` otherwise.
- **Tested by**: `matrix[<id>]` is `tests/test_k8s_capability_matrix.py::test_row[<id>]` (the request shape is
  accepted); other entries are test ids under `tests/`.

## Counts

Counts: read 27, generic 33, typed 55, client-side 5, not supported 8 (128 rows).

## Decisions behind the less obvious rows

- **Categories.** Every generic operation carries `<verb>:<Kind>[/<subresource>]` (`delete:Namespace`, `patch:Node`,
  `create:ClusterRoleBinding`, `patch:Deployment/scale`, `exec:Pod`, `portforward:Pod`); `pending_action.categories`
  lists them sorted and unique, so a guardrail can key on them like typed action names. A server-side apply's verb is
  `patch` and its category `apply:<Kind>`; a cp is the `exec` it runs. The caller contract is in
  [K8S_AGENT_INTERFACE.md](K8S_AGENT_INTERFACE.md).
- **Controller-owned targets.** An update, patch or apply of a HorizontalPodAutoscaler KEDA generated (owned by a
  ScaledObject, or named `keda-hpa-*`) is refused as ineffective (KEDA reverts it within seconds), naming the
  ScaledObject whose minReplicaCount / maxReplicaCount to change. Any other object with a controller ownerReference
  is changed as asked. Only a write to a field the controller itself writes carries a high risk "controller
  <Kind>/<name> will overwrite this; change <Kind>/<name> to make it last": a ReplicaSet's replicas, minReadySeconds,
  template or replica annotations (Deployment), a pod's identity labels, hostname, subdomain or volumes (StatefulSet),
  an EndpointSlice's endpoints, ports, address type or labels (Service); for a controller the agent does not know,
  any field outside labels and annotations. A label or annotation on a ReplicaSet's pod, or a CronJob Job's
  parallelism, stays and carries none; a pod or Job its controller makes from a template gets a note that its
  replacements lack the change. Status, resize, ephemeral containers, approval and finalize carry no such risk.

- **POSTs that are reads.** SelfSubjectAccessReview (`can-i`), SelfSubjectRulesReview (`can-i-list`) and
  SelfSubjectReview (`whoami`) store nothing and answer about the caller itself: reads, through a client method with
  fixed paths and a body built in code (no Impersonate headers, no user or group field).
- **POSTs that are changes.** `can-i --as` would need impersonation (acting as someone else). A SubjectAccessReview
  names another user and shows what they may do; a TokenReview carries a credential and tells whether it works.
  Both are generic operations. Their `dryRun=All` returns the real verdict (seen on kind 1.37: a TokenReview dry run
  authenticated a ServiceAccount token and named its user), so they are never dry-run before approval
  (`operations.not_dry_runnable`), and `diff` refuses them. The create-only resources a kube-apiserver 1.37 serves are
  exactly the six review kinds and core `bindings`; a `Binding` is `pods/binding` by another path and is never
  dry-run either. A TokenReview takes the token by `$secretRef`.
- **diff** is a server-side dry run returned as a read. It goes through the same checks as a proposal and is only
  sent where the dry run is known to be honoured (`discovery.dry_run_supported`); `operations.execute` refuses a dry
  run of what would act, and the read passes `dry_run=True` as a constant. Values the request supplies are masked
  without fingerprints, so a diff cannot test a guess of a Secret value.
- **portforward** is raw TCP for one exchange; **proxy** stays one HTTP request. **cp** is text only, lowered to the
  exec it is, so the approver sees the exact command and content. Reading a file out of a container is still exec
  and needs approval.
- **raw** reads only the non-resource paths that are safe to show unapproved (version, health, metrics, OpenAPI, API
  discovery, the service-account issuer's public discovery). Control-plane logs, `/debug` (pprof), `/flagz`, `/statusz`
  and every other non-resource path can hold sensitive data, so reading one is a `get` operation: shown to the approver,
  never dry-run, high risk, its answer scrubbed, bounded and fenced, and a binary answer not returned. `/flagz` holds no
  secret values on kind but lists key file paths, etcd endpoints and the authentication setup. Resource paths stay
  refused, so every object comes through get/list, where it is sanitized as one.

## The matrix

| id | kubectl / API | Support | How the agent does it | Approval | Tested by | Notes / limits |
|---|---|---|---|---|---|---|
| `get` | `kubectl get` (one object, a list, `-l`, `--field-selector`, `-A`, `-o yaml/json`) | read | `get` / `list` read of any served kind (`read_resources`); `query_resources` for tables | no | matrix[get]<br>test_k8s_operations.py::test_full_objects_are_scrubbed<br>test_k8s_operations.py::test_a_secret_is_read_with_every_value_masked | Whole objects, sanitized: Secret values masked, credentials scrubbed, managedFields and last-applied dropped. A list is whole, unless the request states a limit. |
| `get-watch` | `kubectl get -w` | read | `watch` read | no | matrix[get-watch]<br>test_k8s_operations.py::test_logs_watch_raw_and_api_resources_are_reads | At most 60 s and 10,000 events per read; a longer watch is several reads. |
| `get-raw` | `kubectl get --raw <non-resource path>` (version, health, metrics, OpenAPI, discovery) | read | `raw` read of the paths safe to show unapproved: /version, /healthz, /livez, /readyz, /metrics..., /openapi/..., /api, /apis, /.well-known/openid-configuration, /openid/v1/jwks | no | matrix[get-raw]<br>test_k8s_kubectl_reads.py::test_raw_reads_only_the_non_resource_paths_safe_to_show | A resource path (`/api/v1/...` objects) is refused: it is read with get/list so it is sanitized as an object. Any other non-resource path is the approved `get` operation (row `get-raw-sensitive`). Text answers are scrubbed and fenced. |
| `get-raw-sensitive` | `kubectl get --raw /logs/...`, `/debug/...` (pprof), `/flagz`, `/statusz` and any other non-resource path | generic | `get` operation of the path (`{"verb": "get", "path"}`), category `get:nonresource/<first segment>` | yes | matrix[get-raw-sensitive]<br>test_k8s_portforward_cp.py::test_a_sensitive_non_resource_path_is_read_only_once_approved<br>integration/kind/test_capability_additions_kind.py::test_flagz_and_pprof_are_read_only_through_an_approved_get | Control-plane logs, profiles and the API server's flags can hold credentials, request bodies or memory contents. Never dry-run; high risk; the answer is scrubbed, bounded and fenced; a binary answer (a heap profile) is not returned. |
| `describe` | `kubectl describe` | read | `describe` read: the object, its events (`involvedObject`), its owner chain, a pod's container states | no | matrix[describe]<br>test_k8s_kubectl_reads.py::test_describe_a_pod_gives_its_events_owners_and_container_states<br>integration/kind/test_capability_additions_kind.py::test_describe_explain_raw_and_self_reviews | All its events, or the newest N the request states. Owners are re-read and checked by uid. |
| `explain` | `kubectl explain <kind>[.field]` | read | `explain` read from `/openapi/v3/<group-version>`; whole sub-documents through `raw` | no | matrix[explain]<br>test_k8s_kubectl_reads.py::test_explain_walks_the_openapi_schema_like_kubectl | Descriptions are fenced as untrusted (a CRD author wrote them) and scrubbed; field names are listed as values so none is blanked. |
| `events` | `kubectl events` | read | `list` of Event (field selectors on `involvedObject.*`, `type`, `reason`); `describe` for one object | no | matrix[events] | Core v1 events; events.k8s.io/v1 with an apiVersion. |
| `logs` | `kubectl logs` (`-c`, `-p`, `--tail`, `--since`, `--timestamps`) | read | `logs` read | no | matrix[logs]<br>test_k8s_operations.py::test_logs_watch_raw_and_api_resources_are_reads | Scrubbed and fenced as untrusted; the whole log (its newest 8,000,000 characters), unless the request states a number of lines (the last or the first ones). |
| `logs-follow` | `kubectl logs -f` | not supported | - | n/a | - | A read returns once and is bounded; following a log is repeated `logs` reads with `sinceSeconds`. An open-ended stream has no end at which a result could be returned to the caller. |
| `top-pod` | `kubectl top pod` (`--containers`, `--sort-by`) | read | `top` read of metrics.k8s.io PodMetrics | no | matrix[top-pod]<br>test_k8s_kubectl_reads.py::test_top_pods_and_nodes_sorted | Clear gap (`metrics_api: false`) when metrics-server is missing or not answering. |
| `top-node` | `kubectl top node` | read | `top` read of NodeMetrics, with CPU% and memory% of allocatable | no | matrix[top-node]<br>test_k8s_kubectl_reads.py::test_top_without_metrics_server_says_so |  |
| `api-resources` | `kubectl api-resources` | read | `api-resources` read (discovery) | no | matrix[api-resources] |  |
| `api-versions` | `kubectl api-versions` | read | `raw` read of `/api` and `/apis` | no | matrix[api-versions] |  |
| `version` | `kubectl version` | read | `raw` read of `/version` | no | matrix[version] |  |
| `cluster-info` | `kubectl cluster-info` | read | `raw` read of `/version`, `list` of Services labelled `kubernetes.io/cluster-service=true` | no | matrix[cluster-info] |  |
| `cluster-info-dump` | `kubectl cluster-info dump` | read | several `list` and `logs` reads (20 per request) | no | matrix[cluster-info-dump] | Bounded by the read limits; a full dump is many requests. |
| `auth-can-i` | `kubectl auth can-i <verb> <resource\|path>` | read | `can-i` read (SelfSubjectAccessReview) | no | matrix[auth-can-i]<br>test_k8s_kubectl_reads.py::test_can_i_asks_about_the_agent_itself | About the agent's own identity only. |
| `auth-can-i-list` | `kubectl auth can-i --list` | read | `can-i-list` read (SelfSubjectRulesReview) | no | matrix[auth-can-i-list]<br>test_k8s_kubectl_reads.py::test_can_i_list_and_whoami |  |
| `auth-whoami` | `kubectl auth whoami` | read | `whoami` read (SelfSubjectReview) | no | matrix[auth-whoami]<br>test_k8s_kubectl_reads.py::test_can_i_list_and_whoami | The credential id (token JTI, certificate fingerprint) is masked. |
| `auth-can-i-as` | `kubectl auth can-i --as / --as-group` | generic | `create` SubjectAccessReview (or LocalSubjectAccessReview) operation | yes | matrix[auth-can-i-as]<br>test_k8s_portforward_cp.py::test_a_subject_access_review_is_answered_only_once_approved<br>test_k8s_kubectl_reads.py::test_can_i_for_someone_else_is_refused_not_answered_for_the_agent | Impersonation is not used. A review is never dry-run before approval: its dry run answers for real (seen on kind 1.37). |
| `auth-reconcile` | `kubectl auth reconcile -f` | generic | server-side `apply` of each Role/ClusterRole/binding | yes | matrix[auth-reconcile] | kubectl merges rules client-side; the agent applies the objects as written (risk high/critical for RBAC). |
| `diff` | `kubectl diff` | read | `diff` read: server-side dry run of a create/update/patch/apply | no | matrix[diff]<br>test_k8s_kubectl_reads.py::test_diff_is_a_dry_run_and_changes_nothing<br>integration/kind/test_capability_additions_kind.py::test_diff_is_a_real_dry_run_that_changes_nothing | Only where the dry run is known to be one (built-in groups, CRD groups, aggregated APIs whose OpenAPI declares dryRun); otherwise refused with "propose it". Masked without fingerprints. |
| `wait` | `kubectl wait --for=condition\|jsonpath\|delete\|create` | read | `wait` read (bounded watches) | no | matrix[wait]<br>test_k8s_kubectl_reads.py::test_wait_follows_changes_through_bounded_watches<br>integration/kind/test_capability_additions_kind.py::test_wait_and_rollout_history_follow_the_real_cluster | At most 300 s, and never more than what is left of the step (the read_resources step has 420 s). JSONPath subset: `.field`, `[n]`, `[?(@.k=="v")]`. |
| `rollout-status` | `kubectl rollout status` | read | `rollout-status` read (`wait --for rollout`) | no | matrix[rollout-status]<br>test_k8s_kubectl_reads.py::test_a_rollout_that_cannot_finish_fails_at_once |  |
| `rollout-history` | `kubectl rollout history [--revision]` | read | `rollout-history` read: ReplicaSets / ControllerRevisions by revision, change-cause, images | no | matrix[rollout-history]<br>test_k8s_kubectl_reads.py::test_rollout_history_of_a_deployment<br>test_k8s_kubectl_reads.py::test_rollout_history_of_a_statefulset_from_controller_revisions | All revisions, or the newest N the request states. |
| `rollout-undo` | `kubectl rollout undo [--to-revision]` | typed | typed `rollout_undo`; fallback: `patch` of `spec.template` with the revision's template (from `rollout-history`) | yes | matrix[rollout-undo] |  |
| `rollout-pause` | `kubectl rollout pause` | typed | typed `rollout_pause`; fallback: `patch` `spec.paused: true` | yes | matrix[rollout-pause] |  |
| `rollout-resume` | `kubectl rollout resume` | typed | typed `rollout_resume`; fallback: `patch` `spec.paused: false` | yes | matrix[rollout-resume] |  |
| `rollout-restart` | `kubectl rollout restart` (Deployment, StatefulSet, DaemonSet) | typed | typed `rollout_restart`; fallback: `patch` of the template annotation `kubectl.kubernetes.io/restartedAt` | yes | matrix[rollout-restart] |  |
| `scale` | `kubectl scale` (Deployment, StatefulSet, ReplicaSet, RC) | typed | typed `scale`; fallback: `patch` of the `scale` subresource | yes | matrix[scale] |  |
| `autoscale` | `kubectl autoscale` | typed | typed `autoscale` (create) and `set_autoscaler_bounds` (change); fallback: `create` / `patch` HorizontalPodAutoscaler | yes | matrix[autoscale] | CPU and memory utilization; other metrics by the generic route. |
| `create-file` | `kubectl create -f` | generic | `create` of any served kind | yes | matrix[create-file]<br>test_k8s_operations.py::test_a_request_about_no_workload_is_proposed_as_operations |  |
| `create-deployment` | `kubectl create deployment` | typed | typed `create_deployment`; fallback: `create` Deployment | yes | matrix[create-deployment] |  |
| `create-job` | `kubectl create job` | typed | typed `create_job`; fallback: `create` Job | yes | matrix[create-job] |  |
| `create-job-from` | `kubectl create job --from=cronjob/<n>` | typed | typed `create_job_from_cronjob`; fallback: `create` Job with the CronJob's `jobTemplate` (read first) | yes | matrix[create-job-from] |  |
| `cronjob-suspend` | CronJob suspend (`kubectl patch cronjob <n> -p '{"spec":{"suspend":true}}'`) | typed | typed `suspend_cronjob`; fallback: `patch` `spec.suspend: true` | yes | matrix[cronjob-suspend] | Running Jobs are not stopped. |
| `cronjob-resume` | CronJob resume (`kubectl patch cronjob <n> -p '{"spec":{"suspend":false}}'`) | typed | typed `resume_cronjob`; fallback: `patch` `spec.suspend: false` | yes | matrix[cronjob-resume] |  |
| `create-cronjob` | `kubectl create cronjob` | typed | typed `create_cronjob`; fallback: `create` CronJob | yes | matrix[create-cronjob] |  |
| `create-namespace` | `kubectl create namespace` | typed | typed `create_namespace`; fallback: `create` Namespace | yes | matrix[create-namespace]<br>test_k8s_operations.py::test_an_operation_that_depends_on_an_earlier_one_is_checked_when_it_runs | Sensitive kind: high. |
| `create-quota` | `kubectl create quota` | typed | typed `create_quota`; fallback: `create` ResourceQuota | yes | matrix[create-quota] |  |
| `create-priorityclass` | `kubectl create priorityclass` | typed | typed `create_priorityclass`; fallback: `create` PriorityClass | yes | matrix[create-priorityclass] | Sensitive kind: high. |
| `create-pdb` | `kubectl create poddisruptionbudget` | typed | typed `create_poddisruptionbudget`; fallback: `create` PodDisruptionBudget | yes | matrix[create-pdb] |  |
| `create-role` | `kubectl create role` | typed | typed `create_role`; fallback: `create` Role | yes | matrix[create-role] | RBAC: high. |
| `create-clusterrole` | `kubectl create clusterrole` | typed | typed `create_clusterrole`; fallback: `create` ClusterRole | yes | matrix[create-clusterrole] | critical. |
| `create-rolebinding` | `kubectl create rolebinding` | typed | typed `create_rolebinding`; fallback: `create` RoleBinding | yes | matrix[create-rolebinding] |  |
| `create-clusterrolebinding` | `kubectl create clusterrolebinding` | typed | typed `create_clusterrolebinding`; fallback: `create` ClusterRoleBinding | yes | matrix[create-clusterrolebinding] | critical. |
| `create-serviceaccount` | `kubectl create serviceaccount` | typed | typed `create_serviceaccount`; fallback: `create` ServiceAccount | yes | matrix[create-serviceaccount] |  |
| `create-token` | `kubectl create token` | typed | typed `create_token`; fallback: `create` of the `serviceaccounts/token` subresource | yes | matrix[create-token]<br>test_k8s_operations.py::test_a_token_request_is_never_sent_before_approval | Never dry-run (a dry run mints a working token); the token is masked in the result. |
| `create-secret-generic` | `kubectl create secret generic` | typed | typed `create_secret`; fallback: `create` Secret (`stringData` / `data`, values by `$secretRef` or literal) | yes | matrix[create-secret-generic]<br>test_k8s_operations.py::test_a_secret_ref_is_resolved_only_when_applied_and_never_shown | Values shown as `[SET len<..]`; a masked value written back is refused. |
| `create-secret-tls` | `kubectl create secret tls` | typed | typed `create_secret`; fallback: `create` Secret of type `kubernetes.io/tls` | yes | matrix[create-secret-tls] | Key material by `$secretRef` or literal; never shown. |
| `create-secret-docker-registry` | `kubectl create secret docker-registry` | typed | typed `create_secret`; fallback: `create` Secret of type `kubernetes.io/dockerconfigjson` | yes | matrix[create-secret-docker-registry] |  |
| `create-configmap` | `kubectl create configmap` | typed | typed `create_configmap`; fallback: `create` ConfigMap | yes | matrix[create-configmap] |  |
| `create-service` | `kubectl create service clusterip\|nodeport\|loadbalancer\|externalname` | typed | typed `create_service`; fallback: `create` Service | yes | matrix[create-service] |  |
| `create-ingress` | `kubectl create ingress` | typed | typed `create_ingress`; fallback: `create` Ingress | yes | matrix[create-ingress] |  |
| `expose` | `kubectl expose` | typed | typed `expose`; fallback: `create` Service with the workload's selector (read first) | yes | matrix[expose] |  |
| `run` | `kubectl run` | typed | typed `run`; fallback: `create` Pod | yes | matrix[run] | A command line or env value that scrubbing would change is refused (secretKeyRef instead). |
| `set-image` | `kubectl set image` | typed | typed `set_image`; fallback: strategic `patch` of the container image | yes | matrix[set-image] |  |
| `set-env` | `kubectl set env` | typed | typed `set_env`; fallback: strategic `patch` of the container `env` | yes | matrix[set-env] | Init containers included unless the request names a container. A literal credential is refused; use `valueFrom.secretKeyRef`. |
| `set-resources` | `kubectl set resources` | typed | typed `set_resources` (and `resize_pod` for one running pod in place); fallback: strategic `patch` of the container `resources` | yes | matrix[set-resources] |  |
| `startup-probe` | More time for a container to start (`kubectl patch` of a `startupProbe`) | typed | typed `set_startup_probe`; fallback: strategic `patch` of the container's `startupProbe` | yes | matrix[startup-probe] | The typed action refuses a container with no liveness probe (a startup probe gives it no more time). |
| `expand-pvc` | Grow a volume (`kubectl patch pvc <n>` of `spec.resources.requests.storage`) | typed | typed `expand_pvc`; fallback: `patch` of the claim's storage request | yes | matrix[expand-pvc] | Not reversible (a volume does not shrink); a Git-rendered claim grown in the cluster breaks the next Helm upgrade until Git catches up. |
| `set-serviceaccount` | `kubectl set serviceaccount` | typed | typed `set_service_account`; fallback: `patch` of `spec.template.spec.serviceAccountName` | yes | matrix[set-serviceaccount] | Raised to high (it changes what the pods run as). |
| `set-selector` | `kubectl set selector` | typed | typed `set_selector`; fallback: `patch` of `spec.selector` | yes | matrix[set-selector] |  |
| `set-subject` | `kubectl set subject` | typed | typed `set_subject`; fallback: JSON `patch` adding to a binding's `subjects` | yes | matrix[set-subject] |  |
| `edit` | `kubectl edit` | generic | `update` (whole object) or `patch` written out by the model from a `get` | yes | matrix[edit] | No interactive editor; the change is shown to the approver as a diff. |
| `delete` | `kubectl delete <kind> <name>` (`--grace-period`, `--cascade`) | typed | typed `delete` (and `delete_pod` for a pod of a Deployment, StatefulSet or DaemonSet); fallback: `delete` (DeleteOptions in the body) | yes | matrix[delete]<br>test_k8s_operations.py::test_writes_are_bound_to_the_uid_that_was_approved | Bound to the approved uid. A delete with `--dry-run` is refused. |
| `delete-selector` | `kubectl delete -l` / `--all` | generic | `deletecollection` with a label/field selector (or none) | yes | matrix[delete-selector]<br>test_k8s_operations.py::test_a_selector_wide_delete_lists_what_it_matches | A request in words for a label selector or every object gets the typed `delete`; any other filter ("all failed pods", "all except x") this route. At most 5,000 matches; the matched set is approved and compared whole. |
| `apply` | `kubectl apply -f` (client-side) | generic | server-side `apply` (`patch_type: apply`) | yes | matrix[apply] | The client-side three-way merge is replaced by server-side apply with the agent's field manager. |
| `apply-server-side` | `kubectl apply --server-side [--force-conflicts] [--field-manager]` | generic | `patch` with `patch_type: apply`, options `force`, `fieldManager` | yes | matrix[apply-server-side] |  |
| `apply-prune` | `kubectl apply --prune` | generic | the applies plus explicit `delete`s / a `deletecollection` of what is to be pruned | yes | matrix[apply-prune] | The prune set is computed client-side by kubectl; here it is written out and approved object by object. |
| `apply-view-last-applied` | `kubectl apply view-last-applied` | not supported | - | n/a | - | The `kubectl.kubernetes.io/last-applied-configuration` annotation is removed from every read: for a Secret it holds the data in clear, and no pattern can sanitize it reliably. |
| `apply-set-last-applied` | `kubectl apply set-last-applied` | generic | `patch` of the annotation | yes | matrix[apply-set-last-applied] | A value holding a mask marker is refused. |
| `apply-edit-last-applied` | `kubectl apply edit-last-applied` | not supported | - | n/a | - | Needs the annotation's current value, which is never shown (see view-last-applied); set-last-applied writes a new one. |
| `patch` | `kubectl patch --type merge\|strategic\|json` | generic | `patch` | yes | matrix[patch]<br>test_k8s_operations.py::test_json_patch_steps_are_judged_together_on_the_patched_object | JSON patch `copy`/`move` and `test` of anything but uid/resourceVersion are refused (they would move or probe hidden values). |
| `replace` | `kubectl replace` | generic | `update` | yes | matrix[replace] |  |
| `replace-force` | `kubectl replace --force` | generic | `delete` then `create` | yes | matrix[replace-force] |  |
| `label` | `kubectl label` | typed | typed `label`; fallback: `patch` of `metadata.labels` | yes | matrix[label] |  |
| `annotate` | `kubectl annotate` | typed | typed `annotate`; fallback: `patch` of `metadata.annotations` | yes | matrix[annotate] |  |
| `cordon` | `kubectl cordon` | typed | typed `cordon`; fallback: `patch` Node `spec.unschedulable: true` | yes | matrix[cordon] |  |
| `uncordon` | `kubectl uncordon` | typed | typed `uncordon`; fallback: `patch` `spec.unschedulable: false` | yes | matrix[uncordon] |  |
| `drain` | `kubectl drain` | typed | typed `drain`; fallback: cordon `patch` plus a `create` of `pods/eviction` per pod | yes | matrix[drain] | The fallback cannot retry evictions a budget holds back; the typed action does. |
| `taint` | `kubectl taint` | typed | typed `taint`; fallback: `patch` of Node `spec.taints` | yes | matrix[taint] |  |
| `certificate-approve` | `kubectl certificate approve` | typed | typed `certificate_approve`; fallback: `update` of `certificatesigningrequests/approval` with an `Approved` condition | yes | matrix[certificate-approve] | high. |
| `certificate-deny` | `kubectl certificate deny` | typed | typed `certificate_deny`; fallback: `update` of the `approval` subresource with a `Denied` condition | yes | matrix[certificate-deny] |  |
| `attach` | `kubectl attach` (non-interactive) | generic | `attach` (bounded time and output, optional stdin) | yes | matrix[attach]<br>test_k8s_operations.py::test_attach_and_proxy_go_through_approval_too | Output scrubbed of the pod's Secrets and fenced. |
| `exec` | `kubectl exec -- <argv>` | generic | `exec` (argv, optional stdin, bounded) | yes | matrix[exec]<br>test_k8s_operations.py::test_exec_is_proposed_without_running_and_runs_only_when_approved | `failed` when the command cannot be started, `unknown` when the connection ends before its exit code. |
| `exec-interactive` | `kubectl exec -it` / `kubectl attach -it` (TTY session) | not supported | - | n/a | - | An interactive session cannot be approved upfront: each line typed would run unapproved. A bounded exec/attach with the whole command or stdin is approved instead. |
| `port-forward` | `kubectl port-forward pod/<n> <port>` (one exchange) | generic | `portforward`: connect, send a bounded text payload, read a bounded answer, close | yes | matrix[port-forward]<br>test_k8s_portforward_cp.py::test_portforward_is_proposed_without_connecting_and_runs_only_when_approved<br>integration/kind/test_capability_additions_kind.py::test_portforward_round_trip_and_a_closed_port | Payload shown verbatim (refused if scrubbing would change it); answer scrubbed and fenced; binary answers are not returned. A Service or Deployment is forwarded through one of its pods (named by the model). |
| `port-forward-listener` | `kubectl port-forward` as a long-lived local listener | not supported | - | n/a | - | The agent runs in its worker, not on the caller's machine: there is no local port to give, and an open tunnel would carry traffic nobody approved. Each exchange is its own approved `portforward`. |
| `proxy` | `kubectl proxy` / API server proxy to a pod, service or node | generic | `proxy` (one HTTP request per operation; GET/HEAD to a pod or service, or to a node's health, stats and metrics paths, medium; others high) | yes | matrix[proxy]<br>test_k8s_operations.py::test_a_proxied_request_to_a_service_is_scrubbed_of_its_namespaces_secrets | A redirect is returned, not followed. `kubectl proxy`'s local listener is not offered, for the reason above. |
| `cp-from` | `kubectl cp <pod>:<file> <local>` (text file) | generic | `cp` with `direction: from`, run as `exec cat -- <path>` | yes | matrix[cp-from]<br>test_k8s_portforward_cp.py::test_cp_from_a_container_is_an_approved_exec_of_cat<br>integration/kind/test_capability_additions_kind.py::test_cp_into_and_out_of_a_container | A read from a container is still exec, so it needs approval. The answer is the file as scrubbed text, at most 64 KB. |
| `cp-to` | `kubectl cp <local> <pod>:<file>` (text file) | generic | `cp` with `direction: to`, run as `exec sh -c 'printf %s "$2" > "$1"' sh <path> <content>` | yes | matrix[cp-to]<br>test_k8s_portforward_cp.py::test_cp_into_a_container_shows_the_content_in_the_command_it_runs<br>integration/kind/test_capability_additions_kind.py::test_cp_into_and_out_of_a_container | Content shown whole in the command (at most 16,000 characters); the path and the content are arguments, never shell text. Not stdin: on kind, an exec whose stdin was written and closed at once lost the data 3 times, all under load (2 under shared-host load, 1 in 60 in a CPU-throttled loop; 0 in about 2,000 runs otherwise; cause unconfirmed). Needs `sh` and `printf` in the image. |
| `cp-binary` | `kubectl cp` of a binary file or a directory | not supported | - | n/a | - | What goes in must be shown to the approver as it is, and what comes out must be scrubbed: neither is possible for binary data. `tar` (what kubectl uses for directories) is not in every image. A binary read returns `binary: true` and no content. |
| `debug-ephemeral` | `kubectl debug <pod> --image` (ephemeral container) | typed | typed `debug`; fallback: strategic `patch` of `pods/ephemeralcontainers` | yes | matrix[debug-ephemeral] |  |
| `debug-copy` | `kubectl debug <pod> --copy-to` | typed | typed `debug`; fallback: `create` of the copied Pod (spec read first, changes written out) | yes | matrix[debug-copy] | The copy has no node, labels or probes. |
| `debug-node` | `kubectl debug node/<n>` | typed | typed `debug`; fallback: `create` Pod on the node (`nodeName`, hostPID/hostNetwork, hostPath `/`) | yes | matrix[debug-node] | Rated critical (host namespaces, the node's root file system). |
| `kustomize` | `kubectl kustomize` / `apply -k` | client-side | - | n/a | - | Rendering a kustomization is local work of the kubectl client (no API call). The rendered objects can be applied as generic operations; Flux Kustomizations are handled as custom resources. |
| `completion` | `kubectl completion` | client-side | - | n/a | - | Shell completion scripts of the kubectl binary; nothing in the cluster. |
| `config` | `kubectl config` | client-side | - | n/a | - | The local kubeconfig file. The agent has no kubeconfig: it uses its pod's ServiceAccount only. |
| `plugin` | `kubectl plugin` | client-side | - | n/a | - | Local executables on the caller's PATH; whatever API calls a plugin makes are covered by the rows above. |
| `alpha` | `kubectl alpha` | client-side | - | n/a | - | Changing set of experimental client commands; the API operations they make are covered by the rows above. |
| `create-raw` | `kubectl create\|replace\|delete --raw <path>` | not supported | - | n/a | - | A write to an arbitrary path bypasses discovery, the dry run and target verification. Every resource and subresource write is reachable through the generic verbs; the one non-resource write kube-apiserver serves (PUT /debug/flags/v, log verbosity) is not offered. |
| `api-every-verb` | API: get, list, watch, create, update, patch, delete, deletecollection on every served resource | generic | reads for get/list/watch; generic operations checked against discovery for the rest | yes | matrix[api-every-verb]<br>test_k8s_operations.py::test_discovery_resolves_kinds_plurals_and_short_names | A verb discovery does not list for the resource is refused with what it serves. |
| `api-status` | API: `status` subresource | generic | `update` / `patch` with `subresource: status` | yes | matrix[api-status] | Not traceable: never re-sent on retry. |
| `api-scale` | API: `scale` subresource | generic | `patch` / `update` with `subresource: scale` | yes | matrix[api-scale] |  |
| `api-eviction` | API: `pods/eviction` | generic | `create` with `subresource: eviction` | yes | matrix[api-eviction] |  |
| `api-binding` | API: `pods/binding` | generic | `create` with `subresource: binding` | yes | matrix[api-binding] | Never dry-run (not known to honour it). |
| `api-resize` | API: `pods/resize` | typed | typed `resize_pod`; fallback: `patch` with `subresource: resize` | yes | matrix[api-resize] |  |
| `api-ephemeralcontainers` | API: `pods/ephemeralcontainers` | generic | `patch` with `subresource: ephemeralcontainers` | yes | matrix[api-ephemeralcontainers] |  |
| `api-approval` | API: `certificatesigningrequests/approval` | generic | `update` with `subresource: approval` | yes | matrix[api-approval] |  |
| `api-token` | API: `serviceaccounts/token` | generic | `create` with `subresource: token` | yes | matrix[api-token] |  |
| `api-finalize` | API: `namespaces/finalize` | generic | `update` with `subresource: finalize` | yes | matrix[api-finalize] |  |
| `api-log` | API: `pods/log` | read | `logs` read | no | matrix[api-log] |  |
| `api-connect` | API: `pods/exec`, `pods/attach`, `pods/portforward`, `pods\|services\|nodes/proxy` | generic | the `exec`, `attach`, `portforward` and `proxy` verbs only | yes | matrix[api-connect]<br>test_k8s_operations.py::test_a_connect_subresource_is_never_dry_run_or_read | Refused as a subresource of create/update/patch/get (a proxied write ignores dryRun). |
| `api-crd` | API: CustomResourceDefinitions and their custom resources | generic | `create`/`patch`/`delete` of the CRD; custom resources by discovery, also in the same proposal as their CRD | yes | matrix[api-crd]<br>test_k8s_operations.py::test_a_group_the_api_server_serves_itself_is_dry_run_without_asking_openapi | Reads of any custom resource; CRD groups are dry-run like built-in ones. |
| `api-aggregated` | API: aggregated APIs (APIService with its own server, e.g. metrics.k8s.io) | read | reads; writes are generic operations dry-run only when their OpenAPI declares dryRun | no | matrix[api-aggregated]<br>test_k8s_operations.py::test_a_dry_run_is_only_sent_where_it_is_known_to_be_one | Otherwise `not_dry_runnable` with the reason, and `diff` refuses. |
| `api-nonresource` | API: non-resource URLs (GET) | read | `raw` read of the paths safe to show; every other non-resource path as an approved `get` operation | no | matrix[api-nonresource] | See `get-raw` and `get-raw-sensitive`. |
| `api-watch` | API: watch | read | `watch` and `wait` reads | no | matrix[api-watch] |  |
| `api-deletecollection` | API: deletecollection | generic | `deletecollection` | yes | matrix[api-deletecollection] | Without a selector: critical. |
| `api-self-reviews` | API: SelfSubjectAccessReview, SelfSubjectRulesReview, SelfSubjectReview | read | `can-i`, `can-i-list`, `whoami` | no | matrix[api-self-reviews]<br>integration/kind/test_capability_additions_kind.py::test_describe_explain_raw_and_self_reviews | POSTs that store nothing, about the agent itself. |
| `api-reviews` | API: SubjectAccessReview, LocalSubjectAccessReview, TokenReview | generic | `create` without a name; the answer (`status`) is in the result | yes | matrix[api-reviews]<br>test_k8s_portforward_cp.py::test_a_token_review_takes_the_token_by_reference_and_never_shows_it<br>integration/kind/test_capability_additions_kind.py::test_reviews_answer_for_real_in_a_dry_run_so_they_wait_for_approval | Never dry-run. A TokenReview takes the token by `$secretRef`; a literal one is masked in the display. |
| `flux-reconcile` | `flux reconcile` (Kustomization, HelmRelease, sources) | typed | typed `flux_reconcile` on a HelmRelease, Kustomization, GitRepository, HelmRepository, HelmChart, OCIRepository or Bucket, at the version the cluster serves; fallback: `patch` of the `reconcile.fluxcd.io/requestedAt` annotation | yes | matrix[flux-reconcile]<br>test_k8s_flux_actions.py::test_reconcile_applies_bound_to_the_uid_and_verifies_ready<br>integration/kind/test_flux_actions_kind.py::test_reconcile_dry_runs_writes_bound_to_uid_and_verifies | Writes requestedAt with a token fixed at proposal time, bound to the object's uid; verified when status.lastHandledReconcileAt equals the token and Ready says how it ended. A suspended object is refused as ineffective. A source is rated by the Kustomizations and HelmReleases that use it. |
| `flux-reconcile-options` | `flux reconcile --with-source`, `--force`, `--reset` | typed | typed `flux_reconcile`; the flags are read from the request's words; fallback: `patch` of `requestedAt` with `forceAt` / `resetAt` (HelmRelease), and the source chain's `requestedAt` first | yes | matrix[flux-reconcile-options]<br>test_k8s_flux_actions.py::test_force_and_reset_write_the_same_token_and_force_is_high<br>test_k8s_flux_actions.py::test_reconcile_with_source_runs_the_chain_in_the_clis_order<br>integration/kind/test_flux_actions_kind.py::test_reconcile_with_source_requests_the_chain_in_order | `--force` / `--reset` only on a HelmRelease (same token as requestedAt; a forced upgrade is high). `--with-source` requests each link of the source chain in the CLI's order and waits for it; a link that fails stops the chain (`partially_applied`). |
| `flux-suspend` | `flux suspend` | typed | typed `flux_suspend` (same kinds); fallback: `patch` `spec.suspend: true` | yes | matrix[flux-suspend]<br>test_k8s_flux_actions.py::test_suspend_is_medium_applies_and_holds<br>integration/kind/test_flux_actions_kind.py::test_suspend_then_resume_a_kustomization | Medium; high when the object manages many objects (status.inventory) or the agent itself. Verified by holding. |
| `flux-resume` | `flux resume` | typed | typed `flux_resume` (same kinds); fallback: `patch` `spec.suspend: false` | yes | matrix[flux-resume]<br>test_k8s_flux_actions.py::test_resume_shows_what_is_pending_and_requests_a_reconcile<br>integration/kind/test_flux_actions_kind.py::test_suspend_then_resume_a_kustomization | Also requests a reconcile with a token so the verification can tell the controller acted; shows what is pending (newer source revision, changed spec); prune with a pending revision is high. |
| `helm-release-change` | Helm release managed by Flux (`HelmRelease`: chart version, values) | generic | `patch` of the HelmRelease | yes | matrix[helm-release-change] | Values that hold a credential are refused in favour of `valuesFrom` a Secret. |
| `helm-list` | `helm list` / `helm status` / `helm history` | read | `list` of Secrets labelled `owner=helm` (name, status and version labels), HelmRelease status | no | matrix[helm-list] | The release payload (`data.release`) is masked like any Secret value. |
| `helm-client` | `helm install\|upgrade\|rollback\|uninstall\|get values\|template` | not supported | - | n/a | - | Helm is a client: it renders charts on the caller's machine and keeps release state in `helm.sh/release.v1` Secrets (gzipped, base64). The agent has no chart renderer, never shows Secret data (so release values cannot be read back), and writing release Secrets by hand would corrupt Helm's history. Releases change through a Flux HelmRelease (rows above); the objects a release made can be read, changed or deleted as generic operations. |

## Not supported, and why

- `logs-follow` (`kubectl logs -f`): A read returns once and is bounded; following a log is repeated `logs` reads with `sinceSeconds`. An open-ended stream has no end at which a result could be returned to the caller.
- `apply-view-last-applied` (`kubectl apply view-last-applied`): The `kubectl.kubernetes.io/last-applied-configuration` annotation is removed from every read: for a Secret it holds the data in clear, and no pattern can sanitize it reliably.
- `apply-edit-last-applied` (`kubectl apply edit-last-applied`): Needs the annotation's current value, which is never shown (see view-last-applied); set-last-applied writes a new one.
- `exec-interactive` (`kubectl exec -it` / `kubectl attach -it` (TTY session)): An interactive session cannot be approved upfront: each line typed would run unapproved. A bounded exec/attach with the whole command or stdin is approved instead.
- `port-forward-listener` (`kubectl port-forward` as a long-lived local listener): The agent runs in its worker, not on the caller's machine: there is no local port to give, and an open tunnel would carry traffic nobody approved. Each exchange is its own approved `portforward`.
- `cp-binary` (`kubectl cp` of a binary file or a directory): What goes in must be shown to the approver as it is, and what comes out must be scrubbed: neither is possible for binary data. `tar` (what kubectl uses for directories) is not in every image. A binary read returns `binary: true` and no content.
- `create-raw` (`kubectl create|replace|delete --raw <path>`): A write to an arbitrary path bypasses discovery, the dry run and target verification. Every resource and subresource write is reachable through the generic verbs; the one non-resource write kube-apiserver serves (PUT /debug/flags/v, log verbosity) is not offered.
- `helm-client` (`helm install|upgrade|rollback|uninstall|get values|template`): Helm is a client: it renders charts on the caller's machine and keeps release state in `helm.sh/release.v1` Secrets (gzipped, base64). The agent has no chart renderer, never shows Secret data (so release values cannot be read back), and writing release Secrets by hand would corrupt Helm's history. Releases change through a Flux HelmRelease (rows above); the objects a release made can be read, changed or deleted as generic operations.

## Client-side commands

- `kustomize` (`kubectl kustomize` / `apply -k`): Rendering a kustomization is local work of the kubectl client (no API call). The rendered objects can be applied as generic operations; Flux Kustomizations are handled as custom resources.
- `completion` (`kubectl completion`): Shell completion scripts of the kubectl binary; nothing in the cluster.
- `config` (`kubectl config`): The local kubeconfig file. The agent has no kubeconfig: it uses its pod's ServiceAccount only.
- `plugin` (`kubectl plugin`): Local executables on the caller's PATH; whatever API calls a plugin makes are covered by the rows above.
- `alpha` (`kubectl alpha`): Changing set of experimental client commands; the API operations they make are covered by the rows above.
