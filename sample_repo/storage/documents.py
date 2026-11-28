"""Customer documents: validated S3 uploads via presigned POST plus MongoDB metadata.

Files go straight from the browser to S3; this service only signs requests and keeps a
metadata document per file. Indexing fixture only; bucket names are illustrative.
"""

import re
from datetime import UTC, datetime

from bson import ObjectId
from bson.errors import InvalidId
from botocore.exceptions import ClientError
from fastapi import HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import DuplicateKeyError, PyMongoError

DOCUMENT_BUCKET = "acme-customer-documents"
ALLOWED_TYPES = {"application/pdf": ".pdf", "image/png": ".png", "image/jpeg": ".jpg"}
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def validate_upload(filename: str, content_type: str, size: int) -> str:
    """Check type and size, and return a sanitised file name with the expected extension."""
    if content_type not in ALLOWED_TYPES:
        raise ValueError(f"Unsupported file type {content_type}")
    if not 0 < size <= MAX_UPLOAD_BYTES:
        raise ValueError("File must be between 1 byte and 10 MB")
    stem = SAFE_NAME.sub("-", filename.rsplit(".", 1)[0]).strip("-.")[:80] or "document"
    return stem + ALLOWED_TYPES[content_type]


def presign_upload(s3, owner_id: str, filename: str, content_type: str, size: int) -> dict:
    """Return a 15-minute presigned POST that only accepts this exact type and size limit."""
    key = f"{owner_id}/{datetime.now(UTC):%Y/%m}/{validate_upload(filename, content_type, size)}"
    try:
        post = s3.generate_presigned_post(
            DOCUMENT_BUCKET, key, ExpiresIn=900,
            Fields={"Content-Type": content_type},
            Conditions=[{"Content-Type": content_type}, ["content-length-range", 1, MAX_UPLOAD_BYTES]],
        )
    except ClientError as exc:
        raise HTTPException(status_code=503, detail="Storage signing unavailable") from exc
    return {"key": key, **post}


async def register_document(mongo: AsyncIOMotorDatabase, owner_id: str, key: str, content_type: str) -> str:
    """Save metadata for an uploaded file; the same S3 key cannot be registered twice."""
    try:
        result = await mongo.documents.insert_one({
            "owner_id": owner_id, "key": key, "content_type": content_type, "created_at": datetime.now(UTC),
        })
    except DuplicateKeyError as exc:
        raise HTTPException(status_code=409, detail="Document already registered") from exc
    return str(result.inserted_id)


async def list_documents(mongo: AsyncIOMotorDatabase, owner_id: str, limit: int = 50) -> list[dict]:
    """Newest-first document metadata for one owner."""
    cursor = mongo.documents.find({"owner_id": owner_id}).sort("created_at", -1).limit(min(limit, 200))
    return [{**doc, "_id": str(doc["_id"])} for doc in await cursor.to_list(length=limit)]


async def delete_document(mongo: AsyncIOMotorDatabase, s3, owner_id: str, document_id: str) -> dict:
    """Delete the S3 object first, then its metadata, so no metadata ever points at nothing."""
    try:
        oid = ObjectId(document_id)
    except InvalidId as exc:
        raise HTTPException(status_code=400, detail="Invalid document id") from exc
    try:
        doc = await mongo.documents.find_one({"_id": oid, "owner_id": owner_id})
        if doc is None:
            raise HTTPException(status_code=404, detail="Document not found")
        s3.delete_object(Bucket=DOCUMENT_BUCKET, Key=doc["key"])
        await mongo.documents.delete_one({"_id": oid})
    except PyMongoError as exc:
        raise HTTPException(status_code=503, detail="Document store unavailable") from exc
    return {"deleted": document_id}
