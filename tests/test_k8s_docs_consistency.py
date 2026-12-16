"""The k8s agent's settings and reference RBAC, as the documents state them, against the code and manifests."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
GUIDE = (ROOT / "docs" / "DEVELOPER_GUIDE.md").read_text()
INTERFACE = (ROOT / "docs" / "K8S_AGENT_INTERFACE.md").read_text()
ENV_EXAMPLE = (ROOT / ".env.example").read_text()


def _worker_env_defaults() -> dict[str, str]:
    """Every `os.getenv("K8S_...", "default")` of the k8s worker's code, with its default."""
    found = {}
    for path in (ROOT / "src" / "k8s_agent").rglob("*.py"):
        for name, default in re.findall(r'os\.getenv\(\s*"(K8S_[A-Z_]+)"\s*,\s*"([^"]*)"', path.read_text()):
            found[name] = default
    return found


def test_the_worker_has_tunables_and_every_one_is_documented_with_its_default():
    defaults = _worker_env_defaults()
    assert len(defaults) >= 7
    worker_table = GUIDE.split("### Worker settings", 1)[1].split("\n## ", 1)[0]
    for name, default in defaults.items():
        row = next((line for line in worker_table.splitlines() if line.startswith(f"| `{name}`")), None)
        assert row is not None, f"{name} is not in DEVELOPER_GUIDE's worker settings"
        assert f"| `{default}` |" in row, f"{name}: the guide's default is not {default}"
        assert re.search(rf"^# {name}={re.escape(default)}\b", ENV_EXAMPLE, re.M), f".env.example lacks {name}={default}"


def test_the_sealing_and_self_identity_settings_are_documented_where_an_operator_looks():
    worker_table = GUIDE.split("### Worker settings", 1)[1].split("\n## ", 1)[0]
    for name in ("K8S_AGENT_SEALING_KEY", "K8S_AGENT_SELF_NAMESPACE", "K8S_AGENT_SELF_NAMES"):
        assert f"| `{name}`" in worker_table and re.search(rf"^# {name}=", ENV_EXAMPLE, re.M)
    assert "refusal.sealing_key_missing" in worker_table


# Settings the process reads only to refuse to start when one is set (`Settings.removed_security_settings`).
REFUSED_SETTINGS = [
    "AGENT_AUTH_MODE",
    "AGENT_JWT_PUBLIC_KEYS",
    "AGENT_JWT_PUBLIC_KEYS_FILE",
    "AGENT_APPROVAL_PUBLIC_KEYS",
    "AGENT_APPROVAL_PUBLIC_KEYS_FILE",
]


def test_env_example_offers_no_setting_that_stops_the_process_or_does_nothing():
    from common.settings import Settings

    # The list above is what the code refuses, so a setting cannot be excused below by being added to it.
    given = Settings(_env_file=None, **{name.lower(): "x" for name in REFUSED_SETTINGS})
    assert given.removed_security_settings == REFUSED_SETTINGS
    known = {field.upper() for field in Settings.model_fields}
    for name in re.findall(r"^#? ?(AGENT_[A-Z_]+)=", ENV_EXAMPLE, re.M):
        assert name in known and name not in REFUSED_SETTINGS, f"{name} is in .env.example, and the process does not take it"
    assert not re.search(r"jwt|signed|approval key", ENV_EXAMPLE, re.I)


def test_env_example_names_every_entry_security_setting_and_holds_no_value_but_its_defaults():
    from common.settings import Settings

    # The refused settings are left out: an operator who sets one gets a process that does not start.
    not_entry_security = ("agent_kind", "agent_name", "agent_public_url", "agent_api_keys", *(n.lower() for n in REFUSED_SETTINGS))
    for field in Settings.model_fields:
        if field.startswith("agent_") and field not in not_entry_security:
            assert re.search(rf"^# {field.upper()}=", ENV_EXAMPLE, re.M), f"{field.upper()} is not in .env.example"
    for name, value in re.findall(r"^# (AGENT_[A-Z_]+|K8S_[A-Z_]+)=(\S*)", ENV_EXAMPLE, re.M):
        assert len(value) < 20 and not value.startswith(("-----", "ey")), f"{name} holds something that looks like a secret"


def test_the_reference_rbac_grants_what_the_interface_says_it_grants():
    rules = [r for d in yaml.safe_load_all((ROOT / "docs" / "examples" / "k8s-rbac.yaml").read_text()) if d and d.get("kind") == "ClusterRole" for r in d["rules"]]
    assert {"apiGroups": ["*"], "resources": ["*"], "verbs": ["*"]} in rules
    assert {"nonResourceURLs": ["*"], "verbs": ["*"]} in rules
    assert "and every verb on every non-resource URL; the agent\nitself issues only GET to non-resource URLs" in INTERFACE
    assert "every verb on every resource and non-resource" in GUIDE.replace("\n", " ")


def test_the_read_table_names_the_get_and_watch_parameters_the_code_takes():
    get_row = next(line for line in INTERFACE.splitlines() if line.startswith("| `get` | `kind`"))
    watch_row = next(line for line in INTERFACE.splitlines() if line.startswith("| `watch` |"))
    assert "`subresource?`" in get_row and "`resourceVersion?`" in watch_row and "`labelSelector?`" in watch_row
