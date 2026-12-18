"""Operator-facing copy and offline display of an assessed rollback snapshot."""

import argparse
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from client.sync.blocked_upload_disposition import (
    BlockedUploadDisposition,
    BlockedUploadRecord,
    DispositionHint,
    DispositionRole,
    ExistingUploadChecks,
    RollbackClassification,
    RollbackIncident,
    VerifiedRollbackBlock,
    assess_blocked_upload,
)


def blocked_upload_notice(disposition: BlockedUploadDisposition) -> str | None:
    """Translate the disposition, not the raw incident or queue metadata."""

    match disposition.classification:
        case RollbackClassification.UNRELATED:
            return None
        case RollbackClassification.STILL_INCOMPATIBLE:
            return "上传受阻：7443 上传契约仍不兼容。请联调运维核验并恢复兼容；保留本地记录，不要重试。"
        case RollbackClassification.CAUSE_UNKNOWN:
            return "上传受阻：无法确认兼容性或本次受阻原因。请联系技术支持核查；保留本地记录，不要重试。"
        case RollbackClassification.RESTORED_VERIFIED:
            prefix = "上传受阻：兼容已恢复，本次受阻原因已核实。"
            if (
                disposition.responsible_role is DispositionRole.ON_SITE_OPERATOR
                and disposition.hint is DispositionHint.CONFIRM_REUPLOAD
            ):
                return prefix + "请现场操作员确认是否需要补传；此提示不执行补传，也不代表上传成功。"
            return prefix + "身份或授权尚未核验通过，请联系技术支持核查；保留本地记录，不要重试。"


@dataclass(frozen=True, slots=True)
class _DiagnosticSnapshot:
    record: BlockedUploadRecord
    incident: RollbackIncident
    evidence: VerifiedRollbackBlock | None = None
    checks: ExistingUploadChecks | None = None


def main() -> None:
    parser = argparse.ArgumentParser(description="只读查看经核查的 7443 本地上传诊断快照")
    parser.add_argument("snapshot", type=Path, help="脱敏 JSON 快照；不是运行数据库或原始数据")
    path = parser.parse_args().snapshot
    try:
        snapshot = TypeAdapter(_DiagnosticSnapshot).validate_json(path.read_bytes(), strict=True)
    except (OSError, ValidationError):
        parser.error("无法读取诊断快照，或快照字段不符合要求。")
    notice = blocked_upload_notice(assess_blocked_upload(
        snapshot.record, incident=snapshot.incident, evidence=snapshot.evidence,
        checks=snapshot.checks,
    ))
    if notice is not None:
        print(notice)


if __name__ == "__main__":
    main()
