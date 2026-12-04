import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from common.opencode_runtime import slow_call_log_excerpt  # noqa: E402


def test_the_excerpt_keeps_retry_and_error_lines_and_redacts_secrets(tmp_path):
    log_dir = tmp_path / "data" / "opencode" / "log"
    log_dir.mkdir(parents=True)
    (log_dir / "2026-12-04T055036.log").write_text(
        "INFO  service=session step=0 loop\n"
        "INFO  service=provider status=529 overloaded_error, retrying in 32s\n"
        "INFO  service=bus type=message.part.updated\n"
        "ERROR service=llm x-api-key: sk-ant-api03-abcdefghijklmnop rate limit reached\n"
        "INFO  service=session ms=503 took\n",
        encoding="utf-8",
    )
    (log_dir / "notes.txt").write_text("error that is not in a log file\n", encoding="utf-8")

    lines = slow_call_log_excerpt(str(tmp_path))

    assert len(lines) == 2
    assert "retrying in 32s" in lines[0]
    assert "sk-ant" not in lines[1] and "[redacted]" in lines[1]


def test_the_excerpt_is_empty_without_a_log(tmp_path):
    assert slow_call_log_excerpt(str(tmp_path)) == []
