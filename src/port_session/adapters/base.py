"""VendorAdapter protocol definition (ARCH-01 §5)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from port_session.models import (
    DiagnosticWarning,
    DispositionMode,
    EnvironmentBundle,
    EnvWriteResult,
    GitRoots,
    IRTurn,
    LivenessReport,
    PortIds,
    PortOptions,
    RollbackJournalV2,
    SessionIR,
    SessionSummary,
    SessionWriteResult,
    SourceDispositionJournal,
    VendorId,
)

if TYPE_CHECKING:
    from port_session.transactions import TransactionManager


@runtime_checkable
class VendorAdapter(Protocol):
    vendor: VendorId

    def detect_cli_version(self) -> str | None: ...

    def discover_sessions(
        self, cwd_realpath: str | None, include_all: bool = False, include_exec: bool = False
    ) -> list[SessionSummary]: ...

    def check_liveness(self, session_id: str, ledger_path: str | None = None) -> LivenessReport: ...

    def backup_source(self, session_id: str, backup_dir: Path, allow_active: bool = False) -> dict[str, Any]: ...

    def read_session(
        self, session_id: str, backup_dir: Path | None = None, allow_active: bool = False
    ) -> tuple[SessionIR, list[DiagnosticWarning]]: ...

    def read_environment(
        self, session_ir: SessionIR, src_roots: GitRoots, opts: PortOptions
    ) -> tuple[EnvironmentBundle, list[DiagnosticWarning]]: ...

    def write_environment(
        self,
        bundle: EnvironmentBundle,
        dst_roots: GitRoots,
        target_cwd: str,
        ids: PortIds,
        tx: TransactionManager,
        opts: PortOptions,
    ) -> EnvWriteResult: ...

    def write_session(
        self,
        scrubbed_ir: SessionIR,
        tail_turns: list[IRTurn],
        capsule_md: str,
        capsule_path: Path,
        target_wt: str,
        target_cwd: str,
        ids: PortIds,
        tx: TransactionManager,
        opts: PortOptions,
    ) -> SessionWriteResult: ...

    def validate_target(
        self,
        session_res: SessionWriteResult,
        env_res: EnvWriteResult,
        capsule_path: Path,
        target_wt: str,
        target_cwd: str,
    ) -> None: ...

    def build_launch_command(
        self,
        session_ir: SessionIR,
        session_res: SessionWriteResult,
        env_res: EnvWriteResult,
        capsule_path: Path,
        target_cwd: str,
        ids: PortIds,
        opts: PortOptions,
    ) -> list[str]: ...

    def cleanup_target_session(self, journal: RollbackJournalV2, force: bool = False) -> list[DiagnosticWarning]: ...

    def dispose_source(
        self, session_id: str, mode: DispositionMode, archived_sources_root: Path, opts: PortOptions
    ) -> tuple[str | None, list[DiagnosticWarning]]: ...

    def restore_source(
        self, disp: SourceDispositionJournal, strict_db_restore: bool = False
    ) -> list[DiagnosticWarning]: ...
