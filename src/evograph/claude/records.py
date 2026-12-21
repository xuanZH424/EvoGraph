import asyncio
import shutil
from pathlib import Path

from evograph.claude.session import SessionSpec
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.runtime.transport import TransferEnvironment


async def archive_native_session(
    environment: TransferEnvironment,
    session: SessionSpec,
    archive: Path,
) -> tuple[str, ...]:
    archive.mkdir(parents=True, exist_ok=True)
    missing = []
    errors = []
    try:
        await asyncio.wait_for(
            environment.download_dir(
                str(session.claude_config_dir), archive / "sessions"
            ),
            timeout=30,
        )
    except Exception as error:  # noqa: BLE001
        missing.append("sessions")
        errors.append(type(error).__name__)
    stream = archive / "stream.jsonl"
    if stream.is_file():
        shutil.copyfile(stream, archive / "claude-code.txt")
    else:
        missing.append("claude-code.txt")
    try:
        await asyncio.wait_for(
            environment.download_file(
                str(session.user_prompt_path), archive / "prompt.txt"
            ),
            timeout=30,
        )
    except Exception as error:  # noqa: BLE001
        missing.append("prompt.txt")
        errors.append(type(error).__name__)
    atomic_write(
        archive / "native-records.json",
        canonical_bytes(
            {
                "session_id": session.session_id,
                "role": session.role,
                "missing": missing,
                "errors": errors,
            }
        ),
    )

    return tuple(errors)
