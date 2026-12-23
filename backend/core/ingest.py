import csv
import io
import os
from fastapi import UploadFile, HTTPException

try:
    import PyPDF2
    HAS_PDF = True
except ImportError:
    HAS_PDF = False

try:
    from docx import Document
    HAS_DOCX = True
except ImportError:
    HAS_DOCX = False

_MAX_UPLOAD_BYTES = 5 * 1024 * 1024
_ALLOWED_EXTS = {".csv", ".pdf", ".docx", ".txt", ".md"}


class FileProcessor:
    @staticmethod
    async def extract_text(file: UploadFile) -> str:
        """Extracts text content strictly from allowlisted file types with magic-byte and size checks."""
        safe_name = os.path.basename((file.filename or "").replace("\\", "/")).strip()
        _, ext = os.path.splitext(safe_name.lower())
        if ext not in _ALLOWED_EXTS:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported file type: {ext or 'unknown'}. Allowed: {sorted(_ALLOWED_EXTS)}",
            )

        content = await file.read(_MAX_UPLOAD_BYTES + 1)
        if len(content) == 0:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")
        if len(content) > _MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Uploaded file exceeds 5 MB limit.")
        if content.startswith((b"MZ", b"\x7fELF", b"\xfe\xed\xfa", b"\xcf\xfa\xed\xfe")):
            raise HTTPException(status_code=400, detail="Executable file content is forbidden.")

        if ext == ".csv":
            if b"\x00" in content:
                raise HTTPException(status_code=400, detail="Invalid binary content in CSV.")
            return FileProcessor._parse_csv(content)
        elif ext == ".pdf":
            if not content.startswith(b"%PDF-"):
                raise HTTPException(status_code=400, detail="Invalid PDF file signature.")
            return FileProcessor._parse_pdf(content)
        elif ext == ".docx":
            if not content.startswith(b"PK\x03\x04"):
                raise HTTPException(status_code=400, detail="Invalid DOCX file signature.")
            return FileProcessor._parse_docx(content)
        else:
            if b"\x00" in content:
                raise HTTPException(status_code=400, detail="Invalid binary content in text file.")
            try:
                return content.decode("utf-8")
            except UnicodeDecodeError:
                raise HTTPException(status_code=400, detail="File must be valid UTF-8 text.")

    @staticmethod
    def _parse_csv(content: bytes) -> str:
        """Converts CSV rows into a single string for RAG or batch processing."""
        decoded = content.decode("utf-8")
        reader = csv.reader(io.StringIO(decoded))
        return "\n".join([",".join(row) for row in reader])

    @staticmethod
    def _parse_pdf(content: bytes) -> str:
        """Extracts text from PDF buffers."""
        if not HAS_PDF:
            return "PDF parsing currently unavailable (missing PyPDF2 dependency)."

        try:
            reader = PyPDF2.PdfReader(io.BytesIO(content))
            return "\n".join((page.extract_text() or "") for page in reader.pages)
        except Exception:
            raise HTTPException(status_code=400, detail="Failed to parse PDF document.")

    @staticmethod
    def _parse_docx(content: bytes) -> str:
        """Extracts text from DOCX buffers."""
        if not HAS_DOCX:
            return "DOCX parsing currently unavailable (missing python-docx dependency)."

        try:
            doc = Document(io.BytesIO(content))
            return "\n".join([para.text for para in doc.paragraphs])
        except Exception:
            raise HTTPException(status_code=400, detail="Failed to parse DOCX document.")


file_processor = FileProcessor()
