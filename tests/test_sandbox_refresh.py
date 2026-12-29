"""Sandbox refresh and the read-only connection to Dell's archive."""

import os
import subprocess
import sys
from pathlib import Path

from tests.sessions import Session

SCRIPT = Path(__file__).parent.parent / "scripts" / "refresh-sandbox.sh"


def cleanup() -> list[str]:
    """The statements of the script's cleanup transaction."""
    text = SCRIPT.read_text()
    body = text.split("<<'SQL'\n", 1)[1].split("\nSQL\n", 1)[0]
    return [s for s in body.split(";\n") if s.strip()]


async def test_a_production_copy_keeps_no_live_command_state(conn: Session):
    """Copied commands and nightly steps cannot resume. Preserve completed work and the queue."""
    await conn.execute("INSERT INTO runs (kind) VALUES ('nightly')")
    await conn.execute("INSERT INTO workers (name, kinds) VALUES ('prod:1', '{command:ping}')")
    await conn.execute(
        "INSERT INTO work_items (kind, key, state) VALUES "
        "('command:digests', 'a', 'pending'), ('fulltext', '1', 'pending'), "
        "('nightly', 'n', 'pending'), ('nightly:classify', 's', 'pending')"
    )
    await conn.execute(
        "INSERT INTO work_items (kind, key, state, lease_token, lease_until) "
        "VALUES ('command:ping', 'b', 'running', gen_random_uuid(), now() + interval '1h')"
    )
    await conn.execute(
        "INSERT INTO work_items (kind, key, state, outcome) "
        "VALUES ('command:ping', 'd', 'ended', 'done')"
    )
    for statement in cleanup():
        await conn.execute(statement)
    assert await (await conn.execute("SELECT * FROM workers")).fetchall() == []
    assert (
        await (
            await conn.execute("SELECT 1 FROM runs WHERE kind = 'nightly' AND finished_at IS NULL")
        ).fetchall()
        == []
    )
    found = await (
        await conn.execute("SELECT key, state, outcome FROM work_items ORDER BY key")
    ).fetchall()
    assert [(r["key"], r["state"], r["outcome"]) for r in found] == [
        ("1", "pending", None),
        ("a", "ended", "failed"),
        ("b", "ended", "failed"),
        ("d", "ended", "done"),
        ("n", "ended", "failed"),
        ("s", "ended", "failed"),
    ]


def test_only_authenticated_metadata_reads_reach_dell(tmp_path: Path):
    """Use a recording stand-in for ssh. Even a client that asks for acquisition can't write."""
    ssh = tmp_path / "ssh"
    ssh.write_text("#!/bin/sh\ncat >> requests\nprintf '200\\n{}'\n")
    ssh.chmod(0o700)
    client = """
import httpx, os
url = os.environ['LITWATCH_ARCHIVE_URL']
headers = {'Authorization': 'Bearer ' + os.environ['LITWATCH_ARCHIVE_TOKEN']}
with httpx.Client(base_url=url) as c:
    assert c.get('/v1/papers').status_code == 401
    c.headers.update(headers)
    assert c.get('/v1/papers?limit=1').json() == {}
    assert c.get('/v1/papers/hep-th%2F9901001').status_code == 200
    assert c.get('/v1/papers/2610.00001/pdf').status_code == 403
    assert c.put('/v1/papers/2610.00001').status_code >= 400
    assert c.post('/v1/jobs').status_code >= 400
"""
    subprocess.run(
        [SCRIPT.with_name("with-dell-archive.py"), sys.executable, "-c", client],
        cwd=tmp_path,
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}"},
        check=True,
        timeout=15,
    )
    assert (tmp_path / "requests").read_text() == "/v1/papers?limit=1/v1/papers/hep-th%2F9901001"


def test_refresh_refuses_a_remote_database_before_contacting_either_host(tmp_path: Path):
    env = tmp_path / "dev.env"
    env.write_text("LITWATCH_DATABASE_URL=postgresql://user:private@dell:55432/litwatch\n")
    result = subprocess.run([SCRIPT, "--env", env], capture_output=True, text=True)
    assert result.returncode != 0
    assert "expected the local dev database" in result.stderr
    assert "private" not in result.stderr


def test_stopping_the_archive_wrapper_waits_for_the_command_to_exit():
    """A background serve is stopped by its wrapper PID. The command reports its own exit."""
    child = """
import signal, sys
signal.alarm(5)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(42))
print('ready', flush=True)
signal.pause()
"""
    with subprocess.Popen(
        [SCRIPT.with_name("with-dell-archive.py"), sys.executable, "-c", child],
        stdout=subprocess.PIPE,
        text=True,
    ) as wrapper:
        assert wrapper.stdout is not None and wrapper.stdout.readline() == "ready\n"
        wrapper.terminate()
        assert wrapper.wait(timeout=8) == 42
