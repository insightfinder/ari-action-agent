import asyncio
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from common.opencode_runtime import OpencodeStalled, _collect_with_idle_limit, slow_call_log_excerpt  # noqa: E402


async def _spawn(code: str):
    return await asyncio.create_subprocess_exec(
        sys.executable, "-c", code, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )


@pytest.mark.asyncio
async def test_a_silent_child_is_killed_after_the_idle_limit():
    proc = await _spawn("import sys,time; print('{\"type\":\"step\"}', flush=True); time.sleep(30)")
    started = time.monotonic()

    with pytest.raises(OpencodeStalled, match="printed nothing"):
        await _collect_with_idle_limit(proc, "ari-jenkins-read", timeout=60, idle_seconds=0.6, check_seconds=0.1)

    assert time.monotonic() - started < 10
    await asyncio.wait_for(proc.wait(), timeout=5)


@pytest.mark.asyncio
async def test_a_child_that_keeps_printing_is_not_cut_short():
    proc = await _spawn(
        "import sys,time\n"
        "for i in range(6):\n"
        "    print(i, flush=True); time.sleep(0.3)\n"
        "print('err', file=sys.stderr)"
    )

    stdout, stderr = await _collect_with_idle_limit(proc, "ari-jenkins-read", timeout=60, idle_seconds=0.8, check_seconds=0.1)

    assert stdout.decode().split() == ["0", "1", "2", "3", "4", "5"]
    assert stderr.decode().strip() == "err"


@pytest.mark.asyncio
async def test_the_overall_deadline_still_applies():
    proc = await _spawn(
        "import time\n"
        "while True:\n"
        "    print('x', flush=True); time.sleep(0.1)"
    )

    with pytest.raises(RuntimeError, match="timed out"):
        await _collect_with_idle_limit(proc, "ari-jenkins-read", timeout=0.8, idle_seconds=5, check_seconds=0.1)
    await asyncio.wait_for(proc.wait(), timeout=5)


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


def test_the_excerpt_never_reads_through_a_link(tmp_path):
    # The state dir belongs to the step's sandbox uid and this runs as root
    # (II-25859): a ".log" pointing at a file outside must not be read.
    secret = tmp_path / "outside-secret"
    secret.write_text("ERROR TEMPORAL_PAYLOAD_ENCRYPTION_KEY=abc\n", encoding="utf-8")
    log_dir = tmp_path / "state" / "data" / "opencode" / "log"
    log_dir.mkdir(parents=True)
    (log_dir / "evil.log").symlink_to(secret)

    assert slow_call_log_excerpt(str(tmp_path / "state"), everything=True) == []
