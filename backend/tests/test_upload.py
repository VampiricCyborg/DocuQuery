"""Multipart uploads through the real parser, with storage and ingestion mocked."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_current_user, get_db
from app.main import app


@pytest.mark.asyncio
async def test_multipart_upload_reaches_the_route_byte_for_byte():
    """python-multipart does the parsing, so an upgrade must not alter the file."""
    # CRLFs and dashes are what a multipart parser could mistake for a boundary.
    content = b"%PDF-1.7\r\n--not-a-boundary\r\n" + bytes(range(256)) * 512
    received = {}

    async def fake_save(file, db, user_id):
        received.update(name=file.filename, content=await file.read(), user_id=user_id)
        return SimpleNamespace(
            id="d1", filename="d1.pdf", original_filename=file.filename, file_type="pdf",
            file_size=len(content), status="uploaded", total_chunks=0,
            storage_path="uploads/d1.pdf",
            upload_time=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
        )

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u1")
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    try:
        with patch("app.api.upload.save_document", fake_save), \
             patch("app.api.upload._run_pipeline_with_own_session", new_callable=AsyncMock) as pipeline:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post(
                    "/upload", files={"file": ("résumé.pdf", content, "application/pdf")}
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 201
    assert received == {"name": "résumé.pdf", "content": content, "user_id": "u1"}
    pipeline.assert_awaited_once()
