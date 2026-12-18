import uuid

import pytest
import requests
from click.testing import CliRunner

from maptiler.cloud_cli.base import Client, ingest_datasets


class MockedCliRunner(CliRunner):
    def __init__(self, session, *args, **kwargs):
        self.session = session
        super().__init__(*args, **kwargs)

    def invoke(self, *args, **kwargs):
        client = Client(token="Foo")
        client.session = self.session
        return super().invoke(*args, obj=client, **kwargs)


class TestUploadCLI:
    ingest_id = uuid.uuid4()
    document_id = uuid.uuid4()
    upload_url = "https://upload_to.foo"
    datasets_url = "https://service.maptiler.com/v1/datasets"

    @pytest.fixture(scope="session")
    def cli_runner(self, requests_session):
        cli_runner = MockedCliRunner(requests_session)
        return cli_runner

    @pytest.fixture(scope="session")
    def dummy_file(self, tmp_path_factory):
        path = tmp_path_factory.mktemp("data") / "test.mbtiles"
        path.write_text("Bar")
        return str(path)

    @pytest.fixture(scope="session")
    def requests_session(self):
        import requests_mock

        api_session = requests.Session()
        api_session.headers.update({"Authorization": "Token Foo"})
        with requests_mock.Mocker(session=api_session) as session_mock:
            session_mock.post(
                f"{self.datasets_url}/ingest",
                json={
                    "upload_url": self.upload_url,
                    "id": str(self.ingest_id),
                    "state": "upload",
                },
                status_code=200,
            )
            session_mock.post(
                f"{self.datasets_url}/{self.document_id}/ingest",
                json={
                    "upload_url": self.upload_url,
                    "id": str(self.ingest_id),
                    "state": "upload",
                },
                status_code=200,
            )
            session_mock.post(
                f"{self.datasets_url}/ingest/{self.ingest_id}/process",
                json={"id": str(self.ingest_id), "state": "completed"},
                status_code=200,
            )
            yield api_session

    def test_success_ingest_no_document_id(self, cli_runner, requests_mock, dummy_file):
        requests_mock.put(
            self.upload_url,
            text="ok",
            status_code=200,
        )

        result = cli_runner.invoke(ingest_datasets, [dummy_file])
        assert result.exit_code == 0

    def test_success_upload_with_document_id(
        self, cli_runner, requests_mock, dummy_file
    ):
        requests_mock.put(
            self.upload_url,
            text="ok",
            status_code=200,
        )

        result = cli_runner.invoke(
            ingest_datasets, [f"--document-id={self.document_id}", dummy_file]
        )
        assert result.exit_code == 0
