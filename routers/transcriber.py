# Copyright (c) 2025-2026 Sunet.
# Contributor: Kristofer Hallin
#
# This file is part of Sunet Scribe.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import asyncio
from fastapi import APIRouter, UploadFile, Request, Depends, Query, File
from fastapi.responses import JSONResponse, StreamingResponse
from urllib.parse import quote
from db.job import (
    job_create,
    job_remove,
    job_get,
    job_get_all,
    job_update,
    job_result_get,
    job_result_save,
)
from db.models import JobType, JobStatusEnum, OutputFormatEnum
from db.user import (
    user_get_quota_left,
    user_get_private_key,
    user_get,
    user_get_public_key,
)
from typing import Optional
from utils.settings import get_settings
from pathlib import Path
from auth.oidc import get_current_user
from utils.crypto import (
    deserialize_public_key_from_pem,
    load_private_key,
    encrypt_string,
    decrypt_string,
    encrypt_stream_to_file,
    decrypt_data_from_file,
    get_encrypted_file_size,
)
from utils.log import get_logger
from utils.recordings import media_type, original_path
from utils.validators import (
    TranscriptionStatusPut,
    TranscriptionResultPut,
    VideoStreamRequestBody,
)

router = APIRouter(tags=["transcriber"])
settings = get_settings()

api_file_storage_dir = settings.API_FILE_STORAGE_DIR

logger = get_logger()


def decrypt_filename(job: dict, private_key) -> dict:
    """
    Try to decrypt the filename in a job dict, falling back to the raw value.
    """

    if not job.get("filename"):
        return job

    try:
        job["filename"] = decrypt_string(private_key, job["filename"])
    except Exception:
        pass

    return job


@router.get("/transcriber")
async def transcribe(
    request: Request,
    job_id: Optional[str] = Query(None, description="The ID of the job to get"),
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    """
    Transcribe audio file.

    Used by the frontend to get the status of a transcription job.

    Parameters:
        request (Request): The incoming HTTP request.
        job_id (str): The ID of the job to get. If empty, get all jobs for the user.
        status (Optional[JobStatus]): Filter jobs by status.
        user (dict): The current user.

    Returns:
        JSONResponse: The job status or list of jobs.
    """

    if job_id:
        res = await job_get(job_id, user["user_id"])
    else:
        res = await job_get_all(user["user_id"])

    # A recording made in the browser keeps its original for download.
    if isinstance(res, dict) and "jobs" in res:
        for job in res["jobs"]:
            job["has_original"] = original_path(user["user_id"], job["uuid"]).exists()
    elif isinstance(res, dict) and "uuid" in res:
        res["has_original"] = original_path(user["user_id"], res["uuid"]).exists()

    # Try to decrypt filenames
    try:
        data = await request.json()
        encryption_password = data.get("encryption_password", "")
    except Exception:
        encryption_password = ""

    private_key = None

    if encryption_password:
        try:
            raw_private_key = await user_get_private_key(user["user_id"])
            private_key = await load_private_key(
                raw_private_key, encryption_password, user_id=user["user_id"]
            )
        except Exception:
            private_key = None

    if private_key:
        if isinstance(res, dict) and "jobs" in res:
            # ~4 ms of RSA per filename: a long list is most of a second,
            # so it is decrypted in a thread, all of it in one go.
            jobs = res["jobs"]
            res["jobs"] = await asyncio.to_thread(
                lambda: [decrypt_filename(job, private_key) for job in jobs]
            )
        elif isinstance(res, dict) and "uuid" in res:
            res = await asyncio.to_thread(decrypt_filename, res, private_key)

    return JSONResponse(content={"result": res})


@router.post("/transcriber")
async def transcribe_file(
    request: Request,
    file: UploadFile = File(...),
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    """
    Transcribe audio file.

    Used by the frontend to upload an audio file for transcription.

    Parameters:
        request (Request): The incoming HTTP request.
        file (UploadFile): The uploaded audio file.
        user (dict): The current user.

    Returns:
        JSONResponse: The job status.
    """

    user_public_key = await user_get_public_key(user["user_id"])
    user_public_key = deserialize_public_key_from_pem(user_public_key)

    job = await job_create(
        user_id=user["user_id"],
        job_type=JobType.TRANSCRIPTION,
        filename=encrypt_string(user_public_key, file.filename),
    )

    if not (api_user := await user_get(username="api_user")):
        return JSONResponse(
            content={"result": {"error": "API user not found"}}, status_code=500
        )

    public_key = await user_get_public_key(api_user["user_id"])
    public_key = deserialize_public_key_from_pem(public_key)

    try:
        file_path = Path(api_file_storage_dir + "/" + user["user_id"])
        dest_path = file_path / job["uuid"]

        if not file_path.exists():
            file_path.mkdir(parents=True, exist_ok=True)

        await encrypt_stream_to_file(
            public_key,
            file,
            str(dest_path),
            chunk_size=settings.CRYPTO_CHUNK_SIZE,
        )

        job = await job_update(job["uuid"], status=JobStatusEnum.UPLOADED)
    except Exception as e:
        job = await job_update(
            job["uuid"], user["user_id"], status=JobStatusEnum.FAILED, error=str(e)
        )
        return JSONResponse(content={"result": {"error": str(e)}}, status_code=500)

    return JSONResponse(
        content={
            "result": {
                "uuid": job["uuid"],
                "user_id": user["user_id"],
                "status": job["status"],
                "job_type": job["job_type"],
                "filename": file.filename,
            }
        }
    )


@router.delete("/transcriber/{job_id}")
async def delete_transcription_job(
    request: Request,
    job_id: str,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    """
    Delete a transcription job.

    Used by the frontend to delete a transcription job.

    Parameters:
        request (Request): The incoming HTTP request.
        job_id (str): The ID of the job to delete.
        user (dict): The current user.

    Returns:
        JSONResponse: The result of the deletion.
    """

    if not await job_get(job_id, user["user_id"]):
        return JSONResponse(
            content={"result": {"error": "Job not found"}}, status_code=404
        )

    # Delete the job from the database
    await job_remove(job_id)

    # Remove the video file if it exists
    file_path = Path(api_file_storage_dir) / user["user_id"] / f"{job_id}.mp4"
    file_path_enc = Path(api_file_storage_dir) / user["user_id"] / f"{job_id}.mp4.enc"

    if file_path.exists():
        file_path.unlink()

    if file_path_enc.exists():
        file_path_enc.unlink()

    return JSONResponse(content={"result": {"status": "OK"}})


@router.put("/transcriber/{job_id}")
async def update_transcription_status(
    request: Request,
    item: TranscriptionStatusPut,
    job_id: str,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    """
    Update the status of a transcription job.

    Used by the frontend and worker to update the status of a transcription job.

    Parameters:
        request (Request): The incoming HTTP request.
        job_id (str): The ID of the job to update.
        user (dict): The current user.

    Returns:
        JSONResponse: The updated job status.
    """

    quota_left = await user_get_quota_left(user["user_id"])

    if not quota_left:
        logger.warning(f"Quota exceeded for user {user['user_id']}")
        return JSONResponse(
            content={
                "result": {
                    "error": "Quota exceeded, please contact your administrator."
                }
            },
            status_code=403,
        )

    if not (
        job := await job_update(
            job_id,
            user_id=user["user_id"],
            language=item.language,
            model_type="Slower transcription (higher accuracy)",
            speakers=item.speakers,
            status="pending",
            output_format=item.output_format,
            error=None,
        )
    ):
        return JSONResponse(
            content={"result": {"error": "Job not found"}}, status_code=404
        )

    # Try to decrypt the filename for the response
    filename = job["filename"]

    try:
        raw_private_key = await user_get_private_key(user["user_id"])
        if item.encryption_password:
            deserialized_key = await load_private_key(
                raw_private_key,
                item.encryption_password,
                user_id=user["user_id"],
            )
            filename = await asyncio.to_thread(
                decrypt_string, deserialized_key, filename
            )
    except Exception:
        pass

    return JSONResponse(
        content={
            "result": {
                "uuid": job["uuid"],
                "user_id": user["user_id"],
                "status": job["status"],
                "job_type": job["job_type"],
                "filename": filename,
                "language": job["language"],
                "model_type": job["model_type"],
                "output_format": job["output_format"],
            }
        }
    )


@router.put("/transcriber/{job_id}/result")
async def put_transcription_result(
    request: Request,
    item: TranscriptionResultPut,
    job_id: str,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    """
    Upload the transcription result.

    Parameters:
        request (Request): The incoming HTTP request.
        job_id (str): The ID of the job.
        user (dict): The current user.

    Returns:
        JSONResponse: The result of the upload.
    """
    try:
        if not await job_get(job_id, user["user_id"]):
            return JSONResponse(
                content={"result": {"error": "Job not found"}}, status_code=404
            )

        public_key = await user_get_public_key(user["user_id"])
        public_key = deserialize_public_key_from_pem(public_key)

        match item.format:
            case "srt":
                await job_result_save(
                    job_id,
                    user["user_id"],
                    result_srt=encrypt_string(public_key, item.data),
                )
            case "json":
                await job_result_save(
                    job_id,
                    user["user_id"],
                    result=encrypt_string(public_key, item.data),
                )
            case "words":
                await job_result_save(
                    job_id,
                    user["user_id"],
                    result_words=encrypt_string(public_key, item.data),
                )
    except Exception as e:
        logger.error(f"Error saving transcription result for job {job_id}: {e}")
        return JSONResponse(content={"result": {"error": str(e)}}, status_code=500)

    return JSONResponse(content={"result": {"status": "OK"}}, status_code=200)


@router.get("/transcriber/{job_id}/result/{output_format}")
async def get_transcription_result(
    request: Request,
    job_id: str,
    output_format: OutputFormatEnum,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    """
    Get the transcription result.

    Parameters:
        request (Request): The incoming HTTP request.
        job_id (str): The ID of the job.
        output_format (OutputFormatEnum): The desired output format.
        user (dict): The current user.

    Returns:
        JSONResponse: The transcription result.
    """

    data = await request.json()
    encryption_password = data.get("encryption_password", "")
    private_key = await user_get_private_key(user["user_id"])

    if encryption_password == "":
        encrypted_result = False

    if not (job_result := await job_result_get(user["user_id"], job_id)):
        return JSONResponse(
            content={"result": {"error": "Job result not found"}}, status_code=404
        )

    if encryption_password != "" and encryption_password is not None:
        encrypted_result = True

        try:
            deserialized_private_key = await load_private_key(
                private_key, encryption_password, user_id=user["user_id"]
            )
        except Exception:
            encrypted_result = False
    else:
        encrypted_result = False

    match output_format:
        case OutputFormatEnum.TXT:
            content = job_result.get("result", "")

            if encrypted_result:
                try:
                    content = await asyncio.to_thread(
                        decrypt_string, deserialized_private_key, content
                    )
                except ValueError:
                    content = job_result.get("result", "")
        case OutputFormatEnum.SRT:
            content = job_result.get("result_srt", "")

            if encrypted_result:
                try:
                    content = await asyncio.to_thread(
                        decrypt_string, deserialized_private_key, content
                    )
                except ValueError:
                    content = job_result.get("result_srt", "")
        case OutputFormatEnum.CSV:
            pass
        case _:
            return JSONResponse(
                content={"result": {"error": "Unsupported output format"}},
                status_code=400,
            )

    return JSONResponse(
        content={"result": content},
        media_type="text/plain",
    )


@router.get("/transcriber/{job_id}/words")
async def get_transcription_words(
    request: Request,
    job_id: str,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    """
    Get the per-word timings and confidence scores for a job.

    Served separately from the transcription itself: the payload is several
    times larger than the text, and only clients that use it pay for it.

    Returns an empty result rather than 404 when the job predates word
    timings, so callers can treat "no word data" as a normal outcome.

    Parameters:
        request (Request): The incoming HTTP request.
        job_id (str): The ID of the job.
        user (dict): The current user.

    Returns:
        JSONResponse: The word timing payload as a JSON string.
    """

    try:
        data = await request.json()
    except Exception:
        data = {}

    if not isinstance(data, dict):
        data = {}

    encryption_password = data.get("encryption_password", "")

    if not (job_result := await job_result_get(user["user_id"], job_id)):
        return JSONResponse(
            content={"result": {"error": "Job result not found"}}, status_code=404
        )

    content = job_result.get("result_words") or ""

    if not content:
        return JSONResponse(content={"result": ""})

    if encryption_password:
        private_key = await user_get_private_key(user["user_id"])

        try:
            deserialized_private_key = await load_private_key(
                private_key, encryption_password, user_id=user["user_id"]
            )
            content = await asyncio.to_thread(
                decrypt_string, deserialized_private_key, content
            )
        except (ValueError, TypeError):
            content = job_result.get("result_words") or ""

    return JSONResponse(content={"result": content})


@router.post("/transcriber/{job_id}/original")
async def get_original_recording(
    job_id: str,
    item: VideoStreamRequestBody,
    user: dict = Depends(get_current_user),
):
    """
    Download the original of a recording made in the browser.

    Kept encrypted for its owner (see utils/recordings.py), so only the
    owner's encryption password opens it.  A POST, since the password is
    sent in the body.

    Parameters:
        job_id (str): The ID of the job.
        item (VideoStreamRequestBody): Carries the encryption password.
        user (dict): The current user.

    Returns:
        StreamingResponse: The original file.
    """

    job = await job_get(job_id, user["user_id"])
    file_path = original_path(user["user_id"], job_id)

    if not job or not file_path.exists():
        return JSONResponse(
            content={"result": {"error": "Original not found"}}, status_code=404
        )

    try:
        private_key = await load_private_key(
            await user_get_private_key(user["user_id"]),
            item.encryption_password or "",
            user_id=user["user_id"],
        )
    except Exception:
        return JSONResponse(
            content={"result": {"error": "Wrong encryption password"}},
            status_code=403,
        )

    filename = (
        await asyncio.to_thread(decrypt_filename, dict(job), private_key)
    ).get("filename") or "Recording"

    return StreamingResponse(
        decrypt_data_from_file(private_key, str(file_path)),
        media_type=media_type(filename),
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
            "Content-Length": str(get_encrypted_file_size(str(file_path))),
        },
    )
