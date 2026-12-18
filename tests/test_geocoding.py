import json
import uuid
from typing import Any

import pytest
from click.testing import CliRunner

from maptiler.cloud_cli import base
from maptiler.cloud_cli.base import (
    S3UploadResult,
    S3UploadResultPart,
    cli,
)

BASE_URL = "https://service.test"
BATCH_URL = f"{BASE_URL}/v1/geocoding/batch"
DOWNLOAD_URL = "https://s3.test/result.geojson?X-Amz-Signature=secret"
BATCH_ID = str(uuid.uuid4())

FORWARD_PARAMS = {
    "geocode_type": "forward",
    "output_format": "geojson",
    "input_header_row": True,
    "input_columns": ["query"],
}


def batch_response(state="processing", progress=0.0, **kwargs):
    data = {
        "id": BATCH_ID,
        "state": state,
        "filename": "addresses.csv",
        "size": 3,
        "progress": progress,
        "errors": None,
        "upload": None,
        "download_url": None,
    }
    data.update(kwargs)
    return data


@pytest.fixture
def run(tmp_path, monkeypatch):
    uploads = []
    upload_workers = []

    def fake_upload(file, upload, max_workers):
        uploads.append(upload)
        upload_workers.append(max_workers)
        return S3UploadResult(
            parts=[
                S3UploadResultPart(part_id=part.part_id, etag=f'"etag{part.part_id}"')
                for part in upload.parts
            ]
        )

    monkeypatch.setattr(base, "upload_to_s3", fake_upload)
    monkeypatch.setattr(base, "sleep", lambda seconds: None)

    def run(
        params=FORWARD_PARAMS,
        input_name="addresses.csv",
        output_args=None,
        extra_args=(),
    ):
        input_file = tmp_path / input_name
        input_file.write_text("Bar")
        params_file = tmp_path / "params.json"
        params_file.write_text(json.dumps(params))
        if output_args is None:
            output_args = [f"--output={tmp_path / 'out.geojson'}"]
        try:
            runner = CliRunner(mix_stderr=False)  # ty: ignore[unknown-argument]  # click < 8.2
        except TypeError:
            runner = CliRunner()  # click >= 8.2 keeps stderr apart already
        result: Any = runner.invoke(
            cli,
            [
                "--token=Foo",
                f"--base-url={BASE_URL}",
                "geocoding",
                "batch",
                f"--params-file={params_file}",
                *output_args,
                *extra_args,
                str(input_file),
            ],
        )
        result.uploads = uploads
        result.upload_workers = upload_workers
        result.output_file = tmp_path / "out.geojson"
        return result

    return run


def test_batch_success(run, requests_mock):
    requests_mock.post(
        BATCH_URL,
        json=batch_response(
            upload={
                "part_size": 3,
                "parts": [{"part_id": 1, "url": "https://s3.test/upload"}],
            }
        ),
    )
    requests_mock.post(f"{BATCH_URL}/{BATCH_ID}/process", json=batch_response())
    requests_mock.get(
        f"{BATCH_URL}/{BATCH_ID}",
        [
            {"json": batch_response(progress=50.0)},
            {"json": batch_response("completed", 100.0, download_url=DOWNLOAD_URL)},
        ],
    )
    requests_mock.get(DOWNLOAD_URL, content=b'{"type": "FeatureCollection"}')

    result = run()

    assert result.exit_code == 0, result.stderr
    assert result.stdout.splitlines()[-1] == BATCH_ID
    assert result.output_file.read_bytes() == b'{"type": "FeatureCollection"}'
    assert DOWNLOAD_URL not in result.stdout + result.stderr

    create, process = [r for r in requests_mock.request_history if r.method == "POST"]
    assert create.headers["Authorization"] == "Token Foo"
    assert create.json() == {
        "filename": "addresses.csv",
        "size": 3,
        "params": {**FORWARD_PARAMS, "input_format": "csv"},
    }
    assert process.json() == {
        "upload_result": {
            "type": "s3_multipart",
            "parts": [{"part_id": 1, "etag": '"etag1"'}],
        }
    }
    assert result.uploads[0].part_size == 3

    download = requests_mock.request_history[-1]
    assert download.url == DOWNLOAD_URL
    assert "Authorization" not in download.headers


@pytest.mark.parametrize(
    "status_code, message",
    [
        (400, "Invalid request body: params.output_format"),
        (403, "Forbidden"),
    ],
)
def test_batch_create_error_shown_as_is(run, requests_mock, status_code, message):
    requests_mock.post(
        BATCH_URL,
        status_code=status_code,
        json={"errors": [{"msg": message, "message": message}]},
    )

    result = run()

    assert result.exit_code == 1
    assert result.stdout.splitlines() == ["Starting"]
    assert result.stderr.splitlines() == [
        "Could not create batch",
        message,
        "Aborted!",
    ]


def test_batch_failed(run, requests_mock):
    requests_mock.post(
        BATCH_URL,
        json=batch_response(
            upload={"part_size": 3, "parts": [{"part_id": 1, "url": "u"}]}
        ),
    )
    requests_mock.post(
        f"{BATCH_URL}/{BATCH_ID}/process",
        json=batch_response(
            "failed",
            errors=[
                {
                    "category": "invalid_input",
                    "code": "invalid_file",
                    "message": "Could not read the file",
                }
            ],
        ),
    )

    result = run()

    assert result.exit_code == 1
    assert "Could not read the file" in result.stderr
    assert not result.output_file.exists()


def test_batch_reports_id_and_progress(run, requests_mock):
    upload = {"part_size": 3, "parts": [{"part_id": 1, "url": "u"}]}
    requests_mock.post(BATCH_URL, json=batch_response(upload=upload))
    requests_mock.post(
        f"{BATCH_URL}/{BATCH_ID}/process", json=batch_response(upload=upload)
    )
    requests_mock.get(
        f"{BATCH_URL}/{BATCH_ID}",
        [
            {"json": batch_response()},
            {"json": batch_response()},
            {"json": batch_response(progress=42.123)},
            {"json": batch_response("completed", 100.0, download_url=DOWNLOAD_URL)},
        ],
    )
    requests_mock.get(DOWNLOAD_URL, content=b"{}")

    result = run()

    assert result.exit_code == 0, result.stderr
    assert result.stdout.splitlines() == [
        "Starting",
        f"Batch ID: {BATCH_ID}",
        "Uploading",
        "Processing",
        "Waiting for the server to register the upload",
        "Progress: 0.0%",
        "Progress: 42.1%",
        "Downloading",
        "Finished",
        BATCH_ID,
    ]


def test_batch_stdout(run, requests_mock):
    upload = {"part_size": 3, "parts": [{"part_id": 1, "url": "u"}]}
    requests_mock.post(BATCH_URL, json=batch_response(upload=upload))
    requests_mock.post(f"{BATCH_URL}/{BATCH_ID}/process", json=batch_response())
    requests_mock.get(
        f"{BATCH_URL}/{BATCH_ID}",
        json=batch_response("completed", 100.0, download_url=DOWNLOAD_URL),
    )
    requests_mock.get(DOWNLOAD_URL, content=b'{"type": "FeatureCollection"}')

    result = run(output_args=["--stdout"])

    assert result.exit_code == 0, result.stderr
    assert result.stdout_bytes == b'{"type": "FeatureCollection"}'
    assert result.stderr.splitlines() == [
        "Starting",
        f"Batch ID: {BATCH_ID}",
        "Uploading",
        "Processing",
        "Progress: 0.0%",
        "Downloading",
        "Finished",
        BATCH_ID,
    ]
    assert not result.output_file.exists()


@pytest.mark.parametrize(
    "output_args, message",
    [
        ([], "Pass either --output or --stdout"),
        (["--stdout", "--output=out.geojson"], "can't be used together"),
    ],
)
def test_batch_output_options_checked(run, requests_mock, output_args, message):
    result = run(output_args=output_args)

    assert result.exit_code == 2
    assert message in result.stderr
    assert not requests_mock.request_history


def test_batch_input_format_from_extension(run, requests_mock):
    create = requests_mock.post(BATCH_URL, status_code=400, json={"errors": []})

    run(params={"geocode_type": "forward"}, input_name="addresses.xlsx")
    run(params={"geocode_type": "forward", "input_format": "csv"}, input_name="a.xlsx")
    run(params={"geocode_type": "forward"}, input_name="addresses.txt")
    run(params={"geocode_type": "forward"}, input_name="addresses")

    sent = [request.json()["params"] for request in create.request_history]
    assert sent == [
        {"geocode_type": "forward", "input_format": "xlsx"},
        {"geocode_type": "forward", "input_format": "csv"},
        {"geocode_type": "forward", "input_format": "txt"},
        {"geocode_type": "forward"},
    ]
