import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from operator import attrgetter
from pathlib import Path
from time import sleep
from typing import IO, BinaryIO, Optional, Union, cast
from urllib.parse import urljoin
from uuid import UUID

import click
import requests
import urllib3


@dataclass
class Error:
    message: str


@dataclass
class GoogleDriveUpload:
    url: str


@dataclass
class S3UploadPart:
    part_id: int
    url: str


@dataclass
class S3Upload:
    part_size: int
    parts: list[S3UploadPart]


@dataclass
class S3UploadResultPart:
    part_id: int
    etag: str


@dataclass
class S3UploadResult:
    parts: list[S3UploadResultPart]


@dataclass
class IngestResponse:
    id: UUID
    document_id: Optional[UUID]
    state: str
    upload: Union[S3Upload, GoogleDriveUpload, None]
    errors: list[Error]


@dataclass
class Location:
    lat: float
    lon: float


@dataclass
class AutoGeoreferenceResponse:
    id: UUID
    input_document_id: UUID
    output_document_id: Optional[UUID]
    state: str
    errors: list[Error]
    progress: float


@dataclass
class GeocodingBatchResponse:
    id: UUID
    state: str
    progress: float
    upload: Optional[S3Upload]
    download_url: Optional[str]
    errors: list[Error]

    @property
    def status(self) -> str:
        # While the server still waits for the upload, it reports "processing"
        # with the upload instructions set.
        if self.upload is not None:
            return "Waiting for the server to register the upload"
        return f"Progress: {self.progress:.1f}%"


class ClientError(Exception):
    status_code: int
    errors: list[Error]

    def __init__(self, status_code: int, errors: list[Error]):
        self.status_code = status_code
        self.errors = errors


class Client:
    base_url: str
    session: requests.Session

    def __init__(self, token: str, base_url: Optional[str] = None):
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry

        if base_url is None:
            self.base_url = "https://service.maptiler.com"
        else:
            self.base_url = base_url.rstrip("/")

        retries = Retry(total=10, backoff_factor=0.5)
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Token {token}"})
        self.session.mount(self.base_url, HTTPAdapter(max_retries=retries))

    def check(self, response: requests.Response):
        if response.ok:
            return
        if 400 <= response.status_code < 500:
            data = response.json()
            errors = [Error(message=item["message"]) for item in data["errors"]]
        else:
            errors = [Error("Internal server error")]
        raise ClientError(response.status_code, errors)

    def ingest_response(self, data: dict) -> IngestResponse:
        if data.get("upload") is None:
            upload_url = data.get("upload_url")
            if upload_url is not None:
                upload = GoogleDriveUpload(url=upload_url)
            else:
                upload = None
        elif data["upload"]["type"] == "s3_multipart":
            upload = S3Upload(
                part_size=data["upload"]["part_size"],
                parts=[
                    S3UploadPart(part_id=item["part_id"], url=item["url"])
                    for item in data["upload"]["parts"]
                ],
            )
        elif data["upload"]["type"] == "google_drive_resumable":
            upload = GoogleDriveUpload(url=data["upload"]["url"])
        else:
            raise RuntimeError("Unknown upload type", data["upload"]["type"])

        if data.get("errors"):
            errors = [Error(item["message"]) for item in data["errors"]]
        else:
            errors = []

        document_id = data.get("document_id")
        if document_id is not None:
            document_id = UUID(document_id)

        return IngestResponse(
            id=UUID(data["id"]),
            document_id=document_id,
            state=data["state"],
            upload=upload,
            errors=errors,
        )

    def create_ingest(
        self, filename: str, size: int, document_id: Optional[UUID]
    ) -> IngestResponse:
        if document_id is None:
            url = urljoin(self.base_url, "/v1/datasets/ingest")
        else:
            url = urljoin(self.base_url, f"/v1/datasets/{document_id}/ingest")

        response = self.session.post(
            url,
            json={
                "filename": filename,
                "size": size,
                "supported_upload_types": [
                    "s3_multipart",
                    "google_drive_resumable",
                ],
            },
        )
        self.check(response)
        return self.ingest_response(response.json())

    def ingest(self, ingest_id: UUID) -> IngestResponse:
        response = self.session.get(
            urljoin(self.base_url, f"/v1/datasets/ingest/{ingest_id}")
        )
        self.check(response)
        return self.ingest_response(response.json())

    def process_ingest(
        self, ingest_id: UUID, upload_result: Optional[S3UploadResult]
    ) -> IngestResponse:
        url = urljoin(self.base_url, f"/v1/datasets/ingest/{ingest_id}/process")
        if upload_result is None:
            response = self.session.post(url)
        else:
            response = self.session.post(
                url,
                json={
                    "upload_result": {
                        "type": "s3_multipart",
                        "parts": [
                            {
                                "part_id": item.part_id,
                                "etag": item.etag,
                            }
                            for item in upload_result.parts
                        ],
                    }
                },
            )

        self.check(response)
        return self.ingest_response(response.json())

    def cancel_ingest(self, ingest_id: UUID) -> IngestResponse:
        response = self.session.post(
            urljoin(self.base_url, f"/v1/datasets/ingest/{ingest_id}/cancel")
        )
        self.check(response)
        return self.ingest_response(response.json())

    def auto_georeference_response(self, data: dict) -> AutoGeoreferenceResponse:
        if data.get("errors"):
            errors = [Error(item["message"]) for item in data["errors"]]
        else:
            errors = []

        output_document_id = data.get("output_document_id")
        if output_document_id is not None:
            output_document_id = UUID(output_document_id)

        return AutoGeoreferenceResponse(
            id=UUID(data["id"]),
            input_document_id=UUID(data["input_document_id"]),
            output_document_id=output_document_id,
            state=data["state"],
            errors=errors,
            progress=data["progress"],
        )

    def create_auto_georeference(
        self, document_id: UUID, location: Optional[Location]
    ) -> AutoGeoreferenceResponse:
        url = urljoin(self.base_url, f"/v1/datasets/{document_id}/auto_georeference")
        if location is None:
            # Without a location, the service reads it from the input file.
            response = self.session.post(url)
        else:
            response = self.session.post(
                url, json={"location": {"lat": location.lat, "lon": location.lon}}
            )
        self.check(response)
        return self.auto_georeference_response(response.json())

    def auto_georeference(self, task_id: UUID) -> AutoGeoreferenceResponse:
        response = self.session.get(
            urljoin(self.base_url, f"/v1/datasets/auto_georeference/{task_id}")
        )
        self.check(response)
        return self.auto_georeference_response(response.json())

    def cancel_auto_georeference(self, task_id: UUID) -> AutoGeoreferenceResponse:
        response = self.session.post(
            urljoin(self.base_url, f"/v1/datasets/auto_georeference/{task_id}/cancel")
        )
        self.check(response)
        return self.auto_georeference_response(response.json())

    def geocoding_batch_response(self, data: dict) -> GeocodingBatchResponse:
        if data.get("upload") is not None:
            upload = S3Upload(
                part_size=data["upload"]["part_size"],
                parts=[
                    S3UploadPart(part_id=item["part_id"], url=item["url"])
                    for item in data["upload"]["parts"]
                ],
            )
        else:
            upload = None

        if data.get("errors"):
            errors = [Error(item["message"]) for item in data["errors"]]
        else:
            errors = []

        return GeocodingBatchResponse(
            id=UUID(data["id"]),
            state=data["state"],
            progress=data["progress"],
            upload=upload,
            download_url=data.get("download_url"),
            errors=errors,
        )

    def create_geocoding_batch(
        self, filename: str, size: int, params: dict
    ) -> GeocodingBatchResponse:
        response = self.session.post(
            urljoin(self.base_url, "/v1/geocoding/batch"),
            json={"filename": filename, "size": size, "params": params},
        )
        self.check(response)
        return self.geocoding_batch_response(response.json())

    def geocoding_batch(self, batch_id: UUID) -> GeocodingBatchResponse:
        response = self.session.get(
            urljoin(self.base_url, f"/v1/geocoding/batch/{batch_id}")
        )
        self.check(response)
        return self.geocoding_batch_response(response.json())

    def process_geocoding_batch(
        self, batch_id: UUID, upload_result: S3UploadResult
    ) -> GeocodingBatchResponse:
        response = self.session.post(
            urljoin(self.base_url, f"/v1/geocoding/batch/{batch_id}/process"),
            json={
                "upload_result": {
                    "type": "s3_multipart",
                    "parts": [
                        {"part_id": item.part_id, "etag": item.etag}
                        for item in upload_result.parts
                    ],
                }
            },
        )
        self.check(response)
        return self.geocoding_batch_response(response.json())

    def cancel_geocoding_batch(self, batch_id: UUID) -> GeocodingBatchResponse:
        response = self.session.post(
            urljoin(self.base_url, f"/v1/geocoding/batch/{batch_id}/cancel")
        )
        self.check(response)
        return self.geocoding_batch_response(response.json())


S3_UPLOAD_WORKERS = 8

upload_workers_option = click.option(
    "--upload-workers",
    type=click.IntRange(min=1),
    default=S3_UPLOAD_WORKERS,
    show_default=True,
    help="Max number of workers to deploy for file upload",
)


@click.group()
@click.option("--token", type=str, envvar="MAPTILER_TOKEN", required=True)
@click.option("--base-url", type=str, hidden=True)
@click.pass_context
def cli(context: click.Context, token: str, base_url: str):
    context.obj = Client(token=token, base_url=base_url)


@cli.group()
def tiles():
    pass


@tiles.command("ingest")
@click.option("--document-id", type=UUID)
@upload_workers_option
@click.argument("container", type=Path)
@click.pass_context
def ingest_datasets(
    context: click.Context,
    document_id: Optional[UUID],
    upload_workers: int,
    container: Path,
):
    client: Client = context.obj

    click.echo("Starting")
    try:
        ingest = client.create_ingest(
            filename=container.name,
            size=container.stat().st_size,
            document_id=document_id,
        )
    except ClientError as ex:
        click.echo("Could not create ingest", err=True)
        for error in ex.errors:
            click.echo(error.message, err=True)
        raise click.Abort()

    try:
        click.echo("Uploading")
        if isinstance(ingest.upload, S3Upload):
            upload_result = upload_to_s3(container, ingest.upload, upload_workers)
        elif isinstance(ingest.upload, GoogleDriveUpload):
            upload_to_google_drive(container, ingest.upload.url)
            upload_result = None
        else:
            raise RuntimeError

        click.echo("Processing")
        try:
            ingest = client.process_ingest(ingest.id, upload_result)
        except ClientError as ex:
            click.echo("Could not start processing", err=True)
            for error in ex.errors:
                click.echo(error.message, err=True)
            raise click.Abort()

        delay = 5
        while ingest.state not in {"completed", "canceled", "failed"}:
            sleep(delay)
            if delay < 60:
                delay += 1
            ingest = client.ingest(ingest.id)
    except KeyboardInterrupt:
        click.echo("Canceling", err=True)
        client.cancel_ingest(ingest.id)
        raise click.Abort()

    if ingest.state == "completed":
        click.echo("Finished")
        click.echo(ingest.document_id)
    elif ingest.state == "canceled":
        click.echo("Canceled")
    elif ingest.state == "failed":
        click.echo("Failed", err=True)
        for error in ingest.errors:
            click.echo(error.message, err=True)
        raise click.Abort()


class UploadStopped(Exception):
    pass


class PartUploadBody:
    """Body of one part upload: `length` bytes of a file, starting at `offset`.

    Positions are relative to the part. urllib3 uses `tell` and `seek` to rewind
    the body before a retry.

    Once `stop` is set, reading raises `UploadStopped`. urllib3 sends the body in
    small chunks, so this aborts an upload that is in progress.
    """

    def __init__(self, fp: BinaryIO, offset: int, length: int, stop: threading.Event):
        self._fp = fp
        self._offset = offset
        self._length = length
        self._stop = stop
        self.seek(0)

    def read(self, size: Optional[int] = -1) -> bytes:
        if self._stop.is_set():
            raise UploadStopped
        remaining = self._length - self.tell()
        if size is None or size < 0 or size > remaining:
            size = remaining
        return self._fp.read(size)

    def tell(self) -> int:
        return self._fp.tell() - self._offset

    def seek(self, position: int) -> None:
        self._fp.seek(self._offset + position)


def upload_to_s3(
    file: Path, upload: S3Upload, max_workers: int = S3_UPLOAD_WORKERS
) -> S3UploadResult:
    from urllib3.util.retry import Retry

    file_size = file.stat().st_size
    parts = sorted(upload.parts, key=attrgetter("part_id"))
    # No point in starting more threads than there are parts. The pool needs at
    # least one thread even when the list of parts is empty.
    workers = max(1, min(max_workers, len(parts)))

    http = urllib3.PoolManager(
        maxsize=workers, retries=Retry(total=5, backoff_factor=0.5)
    )

    # Set on failure or Ctrl+C, so that the parts being uploaded stop early.
    # Otherwise, the app shutdown would be delayed until all running workers finish
    stop = threading.Event()

    def upload_part(part: S3UploadPart) -> S3UploadResultPart:
        lower = (part.part_id - 1) * upload.part_size
        upper = min(lower + upload.part_size, file_size)
        length = upper - lower

        with file.open("rb") as fp:
            # Content-Length has to be set explicitly, otherwise urllib3 would use
            # chunked transfer encoding, which S3 does not accept.
            response = http.request(
                method="PUT",
                url=part.url,
                headers={"Content-Length": str(length)},
                body=cast(IO, PartUploadBody(fp, lower, length, stop)),
            )
        if response.status >= 400:
            raise RuntimeError(response.status, response.data)

        return S3UploadResultPart(part_id=part.part_id, etag=response.headers["ETag"])

    results = []

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(upload_part, part) for part in parts]
        try:
            for future in as_completed(futures):
                results.append(future.result())
        except BaseException as ex:
            if isinstance(ex, KeyboardInterrupt):
                click.echo("Stopping upload", err=True)
            stop.set()
            for future in futures:
                future.cancel()
            raise

    return S3UploadResult(parts=sorted(results, key=attrgetter("part_id")))


def upload_to_google_drive(file: Path, url: str):
    session = requests.Session()
    file_size = file.stat().st_size
    chunk_size = 10 * 1024 * 1024
    with file.open("rb") as fp:
        retries = 0
        offset = 0
        chunk = fp.read(chunk_size)
        while True:
            if chunk is not None:
                range = "bytes {}-{}/{}".format(
                    offset, offset + len(chunk) - 1, file_size
                )
            else:
                range = "bytes */{}".format(file_size)
            response = session.put(url, data=chunk, headers={"Content-Range": range})
            if response.status_code in {200, 201}:
                return
            elif response.status_code == 308:
                retries = 0
                match = re.fullmatch(r"bytes=\d+-(\d+)", response.headers["Range"])
                offset = int(match.group(1)) + 1
                fp.seek(offset)
                chunk = fp.read(chunk_size)
            elif response.status_code == 403 or response.status_code >= 500:
                if retries > 5:
                    response.raise_for_status()
                timeout = 2**retries
                sleep(timeout)
                retries += 1
                offset = None
                chunk = None
            else:
                response.raise_for_status()


@tiles.command("georeference")
@click.option("--document-id", type=UUID, required=True)
@click.option("--lat", type=click.FloatRange(-90, 90))
@click.option("--lon", type=click.FloatRange(-180, 180))
@click.pass_context
def georeference(
    context: click.Context,
    document_id: UUID,
    lat: Optional[float],
    lon: Optional[float],
):
    client: Client = context.obj

    if (lat is None) != (lon is None):
        raise click.UsageError("--lat and --lon must be passed together")

    if lat is not None and lon is not None:
        location = Location(lat=lat, lon=lon)
    else:
        location = None

    click.echo("Starting")
    try:
        task = client.create_auto_georeference(document_id, location)
    except ClientError as ex:
        click.echo("Could not start georeferencing", err=True)
        for error in ex.errors:
            click.echo(error.message, err=True)
        raise click.Abort()

    click.echo("Processing")
    try:
        delay = 5
        while task.state not in {"completed", "canceled", "failed"}:
            sleep(delay)
            if delay < 60:
                delay += 1
            task = client.auto_georeference(task.id)
    except KeyboardInterrupt:
        click.echo("Canceling", err=True)
        client.cancel_auto_georeference(task.id)
        raise click.Abort()

    if task.state == "completed":
        click.echo("Finished")
        click.echo(task.output_document_id)
    elif task.state == "canceled":
        click.echo("Canceled")
    elif task.state == "failed":
        click.echo("Failed", err=True)
        for error in task.errors:
            click.echo(error.message, err=True)
        raise click.Abort()


@cli.group()
def geocoding():
    pass


@geocoding.command("batch")
@click.option(
    "--params-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    required=True,
    help="JSON file with the geocoding parameters.",
)
@click.option(
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Where to save the result.",
)
@click.option(
    "--stdout",
    "to_stdout",
    is_flag=True,
    help="Write the result to stdout. Status messages go to stderr.",
)
@upload_workers_option
@click.argument(
    "input_file",
    metavar="INPUT",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
)
@click.pass_context
def geocoding_batch(
    context: click.Context,
    params_file: Path,
    output: Optional[Path],
    to_stdout: bool,
    upload_workers: int,
    input_file: Path,
):
    client: Client = context.obj

    if output is not None and to_stdout:
        raise click.UsageError("--output and --stdout can't be used together")
    if output is None and not to_stdout:
        raise click.UsageError("Pass either --output or --stdout")

    # With --stdout, the result goes to stdout, so status messages go to stderr.
    def echo(message):
        click.echo(message, err=to_stdout)

    try:
        params = json.loads(params_file.read_text(encoding="utf-8"))
    except ValueError as ex:
        raise click.BadParameter(str(ex), param_hint="--params-file")
    if not isinstance(params, dict):
        raise click.BadParameter("must be a JSON object", param_hint="--params-file")
    if "input_format" not in params and input_file.suffix:
        params["input_format"] = input_file.suffix[1:]

    echo("Starting")
    try:
        batch = client.create_geocoding_batch(
            filename=input_file.name,
            size=input_file.stat().st_size,
            params=params,
        )
    except ClientError as ex:
        click.echo("Could not create batch", err=True)
        for error in ex.errors:
            click.echo(error.message, err=True)
        raise click.Abort()
    echo(f"Batch ID: {batch.id}")

    try:
        echo("Uploading")
        if batch.upload is None:
            raise RuntimeError("No upload in the response")
        upload_result = upload_to_s3(input_file, batch.upload, upload_workers)

        echo("Processing")
        try:
            batch = client.process_geocoding_batch(batch.id, upload_result)
        except ClientError as ex:
            click.echo("Could not start processing", err=True)
            for error in ex.errors:
                click.echo(error.message, err=True)
            raise click.Abort()

        delay = 5
        last_status = None
        while batch.state not in {"completed", "canceled", "failed"}:
            status = batch.status
            if status != last_status:
                echo(status)
                last_status = status
            sleep(delay)
            if delay < 60:
                delay += 1
            batch = client.geocoding_batch(batch.id)
    except KeyboardInterrupt:
        click.echo("Canceling", err=True)
        client.cancel_geocoding_batch(batch.id)
        raise click.Abort()

    if batch.state == "completed":
        assert batch.download_url
        echo("Downloading")
        download_file(batch.download_url, output)
        echo("Finished")
        echo(batch.id)
    elif batch.state == "canceled":
        echo("Canceled")
    elif batch.state == "failed":
        click.echo("Failed", err=True)
        for error in batch.errors:
            click.echo(error.message, err=True)
        raise click.Abort()


def download_file(url: str, file: Optional[Path]):
    with requests.get(url, stream=True) as response:
        if not response.ok:
            raise RuntimeError("Could not download the result", response.status_code)
        chunks = response.iter_content(chunk_size=1024 * 1024)
        if file is None:
            fp = click.get_binary_stream("stdout")
            for chunk in chunks:
                fp.write(chunk)
            fp.flush()
        else:
            with file.open("wb") as fp:
                for chunk in chunks:
                    fp.write(chunk)
