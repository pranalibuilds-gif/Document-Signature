"""PDF inspection, signature stamping, and completion-certificate generation."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
import uuid

import fitz

from app.models.signature_field import SignatureField


class PdfInspectionError(ValueError):
    """Raised when an uploaded file is not an acceptable PDF."""


class PdfStampingError(ValueError):
    """Raised when a PDF cannot be safely stamped."""


@dataclass(frozen=True)
class PdfInspectionResult:
    page_count: int
    sha256_hex: str
    file_size_bytes: int


@dataclass(frozen=True)
class CertificateParticipant:
    role: str
    name: str
    email: str
    status: str
    timestamp: datetime | None
    ip_address: str | None
    user_agent: str | None


def inspect_pdf_bytes(data: bytes) -> PdfInspectionResult:
    try:
        document = fitz.open(stream=data, filetype="pdf")
    except (fitz.FileDataError, RuntimeError) as exc:
        raise PdfInspectionError("Invalid or corrupted PDF file") from exc

    with document:
        if document.is_encrypted or document.needs_pass:
            raise PdfInspectionError(
                "Encrypted or password-protected PDFs are not supported"
            )
        if not document.is_pdf or document.page_count < 1:
            raise PdfInspectionError("Invalid or corrupted PDF file")
        page_count = document.page_count

    return PdfInspectionResult(
        page_count=page_count,
        sha256_hex=hashlib.sha256(data).hexdigest(),
        file_size_bytes=len(data),
    )


def _signature_rect(page: fitz.Page, field: SignatureField) -> fitz.Rect:
    cropbox = page.cropbox or page.rect
    media_height = page.mediabox.height
    crop_x0 = cropbox.x0
    crop_x1 = cropbox.x1
    crop_y0 = media_height - cropbox.y1
    crop_y1 = media_height - cropbox.y0

    view_x0 = field.x_norm * page.rect.width
    view_y0 = field.y_norm * page.rect.height
    view_x1 = (field.x_norm + field.width_norm) * page.rect.width
    view_y1 = (field.y_norm + field.height_norm) * page.rect.height

    if page.rotation == 0:
        pdf_rect = fitz.Rect(
            crop_x0 + view_x0,
            crop_y1 - view_y1,
            crop_x0 + view_x1,
            crop_y1 - view_y0,
        )
    elif page.rotation == 90:
        pdf_rect = fitz.Rect(
            crop_x0 + view_y0,
            crop_y0 + view_x0,
            crop_x0 + view_y1,
            crop_y0 + view_x1,
        )
    elif page.rotation == 180:
        pdf_rect = fitz.Rect(
            crop_x1 - view_x1,
            crop_y0 + view_y0,
            crop_x1 - view_x0,
            crop_y0 + view_y1,
        )
    elif page.rotation == 270:
        pdf_rect = fitz.Rect(
            crop_x1 - view_y1,
            crop_y1 - view_x1,
            crop_x1 - view_y0,
            crop_y1 - view_x0,
        )
    else:
        raise PdfStampingError(f"Unsupported page rotation: {page.rotation}")

    return pdf_rect * page.transformation_matrix


def stamp_signatures_on_pdf(
    original_pdf_bytes: bytes,
    fields_and_signatures: list[tuple[SignatureField, bytes | str | bool]],
) -> bytes:
    try:
        document = fitz.open(stream=original_pdf_bytes, filetype="pdf")
    except (fitz.FileDataError, RuntimeError) as exc:
        raise PdfStampingError("Stored PDF is invalid or corrupted") from exc

    with document:
        if document.is_encrypted or document.needs_pass:
            raise PdfStampingError("Encrypted PDFs cannot be stamped")
        if not document.is_pdf or document.page_count < 1:
            raise PdfStampingError("Stored PDF is invalid or corrupted")

        try:
            for field, value in fields_and_signatures:
                if field.page_number < 1 or field.page_number > document.page_count:
                    raise PdfStampingError(
                        "Signature field page exceeds the PDF page count"
                    )
                page = document[field.page_number - 1]
                rect = _signature_rect(page, field)
                field_type = getattr(field, "field_type", None)
                field_type_value = getattr(field_type, "value", field_type)
                if field_type_value in (None, "SIGNATURE", "INITIALS"):
                    if not isinstance(value, bytes):
                        raise PdfStampingError("Signature fields require PNG bytes")
                    page.insert_image(
                        rect,
                        stream=value,
                        keep_proportion=True,
                        overlay=True,
                        rotate=page.rotation,
                    )
                elif field_type_value == "CHECKBOX":
                    if not isinstance(value, bool):
                        raise PdfStampingError("Checkbox fields require a boolean")
                    page.draw_rect(rect, color=(0.1, 0.1, 0.1), width=0.8)
                    if value:
                        page.draw_line(
                            fitz.Point(rect.x0 + rect.width * 0.2, rect.y0 + rect.height * 0.5),
                            fitz.Point(rect.x0 + rect.width * 0.45, rect.y1 - rect.height * 0.2),
                            color=(0.1, 0.1, 0.1),
                            width=1.5,
                        )
                        page.draw_line(
                            fitz.Point(rect.x0 + rect.width * 0.45, rect.y1 - rect.height * 0.2),
                            fitz.Point(rect.x1 - rect.width * 0.15, rect.y0 + rect.height * 0.15),
                            color=(0.1, 0.1, 0.1),
                            width=1.5,
                        )
                else:
                    if not isinstance(value, str):
                        raise PdfStampingError("Text fields require text values")
                    fontsize = max(5.0, min(12.0, rect.height * 0.55))
                    page.insert_textbox(
                        rect,
                        value,
                        fontsize=fontsize,
                        fontname="helv",
                        color=(0.1, 0.1, 0.1),
                        align=0,
                        overlay=True,
                    )
            return document.tobytes(garbage=4, deflate=True)
        except PdfStampingError:
            raise
        except (fitz.FileDataError, RuntimeError, ValueError) as exc:
            raise PdfStampingError("Could not stamp the signing image onto the PDF") from exc


def append_completion_certificate(
    stamped_pdf_bytes: bytes,
    *,
    document_id: uuid.UUID,
    title: str,
    routing_label: str,
    original_sha256: str,
    pre_certificate_sha256: str,
    completed_at: datetime,
    participants: list[CertificateParticipant],
) -> bytes:
    try:
        document = fitz.open(stream=stamped_pdf_bytes, filetype="pdf")
    except (fitz.FileDataError, RuntimeError) as exc:
        raise PdfStampingError("Stamped PDF is invalid or corrupted") from exc

    try:
        margin = 36
        max_width = 595 - 2 * margin
        bottom = 806
        y = 35
        page = document.new_page(width=595, height=842)

        def continue_certificate() -> None:
            nonlocal page, y
            page = document.new_page(width=595, height=842)
            y = 35
            page.insert_text(
                fitz.Point(margin, y + 10),
                "Certificate of Completion (continued)",
                fontname="hebo",
                fontsize=10,
                color=(0.12, 0.16, 0.22),
            )
            y += 26

        def split_long_word(word: str, fontsize: float) -> list[str]:
            chunks: list[str] = []
            chunk = ""
            for character in word:
                candidate = chunk + character
                if (
                    chunk
                    and fitz.get_text_length(
                        candidate, fontname="helv", fontsize=fontsize
                    )
                    > max_width
                ):
                    chunks.append(chunk)
                    chunk = character
                else:
                    chunk = candidate
            if chunk:
                chunks.append(chunk)
            return chunks

        def add_text(
            text: str,
            *,
            fontsize: float = 9,
            bold: bool = False,
            color: tuple[float, float, float] = (0.12, 0.16, 0.22),
            gap: float = 2,
        ) -> None:
            nonlocal y
            fontname = "hebo" if bold else "helv"
            words = text.split()
            lines: list[str] = []
            line = ""
            for word in words:
                word_chunks = split_long_word(word, fontsize)
                for chunk in word_chunks:
                    candidate = f"{line} {chunk}".strip()
                    if (
                        line
                        and fitz.get_text_length(
                            candidate, fontname=fontname, fontsize=fontsize
                        )
                        > max_width
                    ):
                        lines.append(line)
                        line = chunk
                    else:
                        line = candidate
            if line:
                lines.append(line)

            line_height = fontsize * 1.4
            for line in lines:
                if y + line_height > bottom:
                    continue_certificate()
                page.insert_text(
                    fitz.Point(margin, y + fontsize),
                    line,
                    fontname=fontname,
                    fontsize=fontsize,
                    color=color,
                )
                y += line_height
            y += gap

        def add_rule() -> None:
            nonlocal y
            if y + 12 > bottom:
                continue_certificate()
            page.draw_line(
                fitz.Point(margin, y),
                fitz.Point(595 - margin, y),
                color=(0.76, 0.80, 0.84),
                width=0.8,
            )
            y += 12

        add_text("Certificate of Completion - Papertrail", fontsize=19, bold=True, gap=5)
        add_rule()
        add_text(f"Document title: {title}", fontsize=10, bold=True)
        add_text(f"Document ID: {document_id}", fontsize=8)
        add_text(f"Routing mode: {routing_label}", fontsize=8)
        timestamp = completed_at
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        add_text(
            f"Completed (UTC): {timestamp.astimezone(timezone.utc).isoformat()}",
            fontsize=8,
            gap=5,
        )

        add_rule()
        add_text("Integrity digests", fontsize=11, bold=True, gap=3)
        add_text(f"Original document SHA-256: {original_sha256}", fontsize=7)
        add_text(
            f"Stamped document (pre-certificate) SHA-256: {pre_certificate_sha256}",
            fontsize=7,
            gap=5,
        )

        add_rule()
        add_text("Participant and event ledger", fontsize=11, bold=True, gap=4)
        for participant in participants:
            add_text(
                f"{participant.role}: {participant.name} - {participant.status}",
                fontsize=8,
                bold=True,
                gap=1,
            )
            add_text(f"Email: {participant.email}", fontsize=7, gap=1)
            participant_timestamp = (
                participant.timestamp.astimezone(timezone.utc).isoformat()
                if participant.timestamp is not None
                and participant.timestamp.tzinfo is not None
                else (
                    participant.timestamp.replace(tzinfo=timezone.utc).isoformat()
                    if participant.timestamp is not None
                    else "Not signed"
                )
            )
            add_text(
                f"Timestamp (UTC): {participant_timestamp} | "
                f"IP: {participant.ip_address or 'Not recorded'}",
                fontsize=7,
                gap=1,
            )
            if participant.user_agent:
                add_text(
                    f"User-Agent: {participant.user_agent[:160]}",
                    fontsize=6,
                    gap=2,
                )

        add_rule()
        add_text(
            "The pre-certificate SHA-256 verifies the stamped agreement pages "
            "before this certificate was attached. The full downloadable bundle "
            "SHA-256 is recorded in the application audit ledger.",
            fontsize=7,
            color=(0.28, 0.32, 0.38),
            gap=0,
        )
        return document.tobytes(garbage=4, deflate=True)
    except PdfStampingError:
        raise
    except (fitz.FileDataError, RuntimeError, ValueError) as exc:
        raise PdfStampingError("Could not append the completion certificate") from exc
    finally:
        document.close()
