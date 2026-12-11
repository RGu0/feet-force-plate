"""The packaged report export must open a PDF dialog, not the diagnostic one."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from client.app import packaged_entry


@pytest.mark.parametrize(
    ("selected", "expected"),
    (
        ("/tmp/a.pdf", Path("/tmp/a.pdf")),
        ("/tmp/b.PDF", Path("/tmp/b.PDF")),
        ("/tmp/c", Path("/tmp/c.pdf")),
        ("/tmp/d.ffpdiag", Path("/tmp/d.ffpdiag.pdf")),
        ("", None),
    ),
)
def test_pdf_destination_always_ends_with_pdf(monkeypatch, selected, expected) -> None:
    shown: list[tuple] = []

    def dialog(*args):
        shown.append(args)
        return selected, ""

    monkeypatch.setattr(packaged_entry.QFileDialog, "getSaveFileName", dialog)

    assert packaged_entry._choose_pdf_destination() == expected
    _, title, default, name_filter = shown[0]
    assert title == "导出 PDF 报告"
    assert default.endswith(".pdf")
    assert name_filter == "PDF 文件 (*.pdf)"


def test_appended_extension_never_overwrites_an_existing_file(
    monkeypatch, tmp_path
) -> None:
    (tmp_path / "report.pdf").write_bytes(b"keep")
    monkeypatch.setattr(
        packaged_entry.QFileDialog,
        "getSaveFileName",
        lambda *args: (str(tmp_path / "report"), ""),
    )

    assert packaged_entry._choose_pdf_destination() == tmp_path / "report (2).pdf"


def test_authenticated_workbench_is_wired_to_the_pdf_dialog() -> None:
    source = inspect.getsource(packaged_entry.compose_authenticated_session)

    assert "export_destination=_choose_pdf_destination" in source
    assert "export_destination=_choose_diagnostic_destination" not in source
