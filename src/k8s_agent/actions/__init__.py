"""Registry of every change this agent can propose. See `base.py`.

The typed actions each know one kind of change and plan it in code: a Deployment's replicas, autoscaler bounds,
resources, startup probe, one of its pods (resize), `expand_pvc` (a StatefulSet's claim-template PVC), and, for a
Deployment, StatefulSet or DaemonSet, a rolling restart, deleting one of its pods and an image change; a
StatefulSet's replicas; a Deployment's rollback and pause/resume; a CronJob's suspend, resume and run-now; a node's
cordon, uncordon and drain; a Flux HelmRelease's, Kustomization's or source's reconcile, suspend and resume; and,
planned from the request alone (`request_level.py`), `delete` of any kind, the `create_*` generators and a certificate
request's approve or deny. The
agent offers every operation and its caller decides what is allowed. Everything else the Kubernetes API can do is
`kube_operations`.
"""

from .autoscale import Autoscale
from .base import ActionSpec, Operation, target_of
from .certificate import CertificateApprove, CertificateDeny
from .cronjob import CreateJobFromCronJob, ResumeCronJob, SuspendCronJob
from .debug import Debug
from .delete_pod import DeletePod
from .delete_resource import DeleteResource
from .expand_pvc import ExpandPvc
from .expose import Expose
from .flux import FluxReconcile, FluxResume, FluxSuspend
from .generators import GENERATORS
from .kube_operations import SPEC as KUBE_OPERATIONS
from .label import Annotate, Label
from .node import Cordon, Drain, Uncordon
from .rollout_pause import RolloutPause, RolloutResume
from .resize_pod import ResizePod
from .rollout_restart import RolloutRestart
from .rollout_undo import RolloutUndo
from .run import Run
from .scale import Scale
from .set_autoscaler_bounds import SetAutoscalerBounds
from .set_image import SetImage
from .set_resources import SetResources
from .set_selector import SetSelector
from .set_startup_probe import SetStartupProbe
from .set_subject import SetSubject
from .set_template import SetEnv, SetServiceAccount
from .taint import Taint

# Order is the order the extraction prompt lists them in; new actions go last so existing names keep their place.
REGISTRY: dict[str, ActionSpec] = {
    spec.name: spec
    for spec in (
        Scale(),
        SetAutoscalerBounds(),
        SetResources(),
        ResizePod(),
        RolloutRestart(),
        DeletePod(),
        ExpandPvc(),
        SetStartupProbe(),
        SetImage(),
        RolloutUndo(),
        RolloutPause(),
        RolloutResume(),
        SuspendCronJob(),
        ResumeCronJob(),
        CreateJobFromCronJob(),
        Cordon(),
        Uncordon(),
        Drain(),
        FluxReconcile(),
        FluxSuspend(),
        FluxResume(),
        Label(),
        Annotate(),
        Taint(),
        SetEnv(),
        SetServiceAccount(),
        SetSelector(),
        SetSubject(),
        Autoscale(),
        Expose(),
        Run(),
        Debug(),
        DeleteResource(),
        *(generator() for generator in GENERATORS),
        CertificateApprove(),
        CertificateDeny(),
        # Not a typed action: any other Kubernetes API operation (kube_operations.py). Its `workload_kinds` is
        # empty, so the extraction prompt never offers it by name; propose_change routes to it.
        KUBE_OPERATIONS,
    )
}
ACTIONS = tuple(REGISTRY)


def known(name: str | None) -> bool:
    return name in REGISTRY


def get(name: str | None) -> ActionSpec:
    try:
        return REGISTRY[name]
    except (KeyError, TypeError):
        raise ValueError(f"unknown action {name!r}") from None


__all__ = ["ACTIONS", "KUBE_OPERATIONS", "REGISTRY", "ActionSpec", "Operation", "get", "known", "target_of"]
