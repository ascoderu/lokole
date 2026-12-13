from base64 import b64encode
from io import BytesIO
from os import listdir
from os import mkdir
from os import remove
from os.path import isdir
from os.path import join
from pathlib import Path
from shutil import rmtree
from tarfile import TarInfo
from tempfile import NamedTemporaryFile
from tempfile import mkdtemp
from unittest import TestCase
from unittest.mock import Mock
from unittest.mock import PropertyMock
from unittest.mock import patch

from libcloud.common.types import LibcloudError
from libcloud.storage.base import Container
from libcloud.storage.drivers.azure_blobs import AzureBlobsConnection
from libcloud.test import MockHttp
from libcloud.storage.types import ContainerAlreadyExistsError
from libcloud.storage.types import ContainerDoesNotExistError
from libcloud.storage.types import ObjectDoesNotExistError
from xtarfile import open as tarfile_open

from opwen_email_server.services.storage import AzureConditionalBlobStorage
from opwen_email_server.services.storage import AzureFileStorage
from opwen_email_server.services.storage import AzureObjectStorage
from opwen_email_server.services.storage import AzureObjectsStorage
from opwen_email_server.services.storage import AzureTextStorage
from opwen_email_server.utils.serialization import from_jsonl_bytes
from opwen_email_server.utils.serialization import to_jsonl_bytes
from opwen_email_server.utils.temporary import create_tempfilename
from opwen_email_server.utils.temporary import removing
from opwen_email_server.utils.unique import NewGuid
from tests.opwen_email_server.helpers import throw


class AzureConditionalBlobMockHttp(MockHttp):

    status = 201
    response_body = ''
    response_headers = {}
    requests = []

    def _container_resource(self, method, url, body, headers):
        self.requests.append({
            'method': method,
            'url': url,
            'body': body,
            'headers': headers,
        })

        reasons = {
            200: 'OK',
            201: 'Created',
            202: 'Accepted',
            404: 'Not Found',
            412: 'Precondition Failed',
        }
        reason = reasons.get(self.status, 'Error')

        return (
            self.status,
            self.response_body,
            self.response_headers,
            reason,
        )


class AzureConditionalBlobStorageTests(TestCase):

    def setUp(self):
        self._storage = AzureConditionalBlobStorage(
            account='account',
            key='key',
            container='container',
            provider='AZURE_BLOBS',
        )

    def test_iter_preserves_resource_names_without_generated_suffix(self):
        resources = [
            Mock(name='resource-one'),
            Mock(name='resource-two'),
        ]
        resources[0].name = 'resource-one'
        resources[1].name = 'resource-two'

        client = Mock()
        client.iterate_objects.return_value = iter(resources)
        self._storage.__dict__['_client'] = client

        self.assertEqual(
            list(self._storage.iter()),
            ['resource-one', 'resource-two'],
        )

    def test_iter_with_prefix_preserves_resource_names(self):
        resource = Mock()
        resource.name = 'prefix/resource-one'

        client = Mock()
        client.iterate_objects.return_value = iter([resource])
        self._storage.__dict__['_client'] = client

        self.assertEqual(
            list(self._storage.iter(prefix='prefix/')),
            ['resource-one'],
        )

    def _given_driver(self, status):
        driver = Mock()
        container = Mock()
        driver.get_container.return_value = container
        driver._get_object_path.return_value = '/container/resource'
        driver.connection.request.return_value.status = status
        return driver

    def test_creates_blob_when_it_does_not_exist(self):
        driver = self._given_driver(201)

        self._storage.__dict__['_driver'] = driver

        result = self._storage.create_if_absent('resource', b'payload')

        self.assertTrue(result)
        driver.connection.request.assert_called_once_with(
            '/container/resource',
            data=b'payload',
            headers={
                'If-None-Match': '*',
                'Content-Length': '7',
                'Content-Type': 'application/octet-stream',
                'x-ms-blob-type': 'BlockBlob',
            },
            method='PUT',
            raw=True,
        )

    def test_returns_false_when_blob_already_exists(self):
        driver = self._given_driver(412)

        self._storage.__dict__['_driver'] = driver

        result = self._storage.create_if_absent('resource', b'payload')

        self.assertFalse(result)

    def test_returns_false_for_409_blob_already_exists(self):
        driver = self._given_driver(409)
        driver.connection.request.return_value.headers = {
            'x-ms-error-code': 'BlobAlreadyExists',
        }

        self._storage.__dict__['_driver'] = driver

        result = self._storage.create_if_absent('resource', b'payload')

        self.assertFalse(result)

    def test_raises_for_unrelated_409_conflict(self):
        driver = self._given_driver(409)
        driver.connection.request.return_value.headers = {
            'x-ms-error-code': 'ContainerBeingDeleted',
        }

        self._storage.__dict__['_driver'] = driver

        with self.assertRaises(LibcloudError):
            self._storage.create_if_absent('resource', b'payload')

    def test_raises_for_unexpected_http_status(self):
        driver = self._given_driver(500)

        self._storage.__dict__['_driver'] = driver

        with self.assertRaises(LibcloudError):
            self._storage.create_if_absent('resource', b'payload')

    def test_rejects_non_bytes_content(self):
        with self.assertRaises(TypeError):
            self._storage.create_if_absent('resource', 'not bytes')

    def test_reads_blob_and_etag(self):
        driver = self._given_driver(200)
        driver.connection.request.return_value.headers = {
            'etag': '"version-1"',
        }
        driver.connection.request.return_value.body = b'payload'

        self._storage.__dict__['_driver'] = driver

        result = self._storage.read_with_etag('resource')

        self.assertEqual(result, (b'payload', '"version-1"'))
        driver.connection.request.assert_called_once_with(
            '/container/resource',
            method='GET',
            raw=True,
        )

    def test_returns_none_when_blob_does_not_exist(self):
        driver = self._given_driver(404)
        self._storage.__dict__['_driver'] = driver

        result = self._storage.read_with_etag('resource')

        self.assertIsNone(result)

    def test_raises_when_read_response_has_no_etag(self):
        driver = self._given_driver(200)
        driver.connection.request.return_value.headers = {}
        driver.connection.request.return_value.body = b'payload'
        self._storage.__dict__['_driver'] = driver

        with self.assertRaises(LibcloudError):
            self._storage.read_with_etag('resource')

    def test_raises_for_unexpected_read_http_status(self):
        driver = self._given_driver(500)
        self._storage.__dict__['_driver'] = driver

        with self.assertRaises(LibcloudError):
            self._storage.read_with_etag('resource')

    def test_replaces_blob_when_etag_matches(self):
        driver = self._given_driver(201)
        self._storage.__dict__['_driver'] = driver

        result = self._storage.replace_if_match(
            'resource',
            b'updated',
            '"version-1"',
        )

        self.assertTrue(result)
        driver.connection.request.assert_called_once_with(
            '/container/resource',
            data=b'updated',
            headers={
                'If-Match': '"version-1"',
                'Content-Length': '7',
                'Content-Type': 'application/octet-stream',
                'x-ms-blob-type': 'BlockBlob',
            },
            method='PUT',
            raw=True,
        )

    def test_returns_false_when_etag_does_not_match(self):
        driver = self._given_driver(412)
        self._storage.__dict__['_driver'] = driver

        result = self._storage.replace_if_match(
            'resource',
            b'updated',
            '"old-version"',
        )

        self.assertFalse(result)

    def test_rejects_non_bytes_replacement_content(self):
        with self.assertRaises(TypeError):
            self._storage.replace_if_match(
                'resource',
                'not bytes',
                '"version-1"',
            )

    def test_rejects_empty_etag(self):
        with self.assertRaises(ValueError):
            self._storage.replace_if_match(
                'resource',
                b'updated',
                '',
            )

    def test_raises_for_unexpected_replacement_http_status(self):
        driver = self._given_driver(500)
        self._storage.__dict__['_driver'] = driver

        with self.assertRaises(LibcloudError):
            self._storage.replace_if_match(
                'resource',
                b'updated',
                '"version-1"',
            )

    def test_deletes_blob_when_etag_matches(self):
        driver = self._given_driver(202)
        self._storage.__dict__['_driver'] = driver

        result = self._storage.delete_if_match('resource', '"version-1"')

        self.assertTrue(result)
        driver.connection.request.assert_called_once_with(
            '/container/resource',
            headers={'If-Match': '"version-1"'},
            method='DELETE',
            raw=True,
        )

    def test_returns_false_when_blob_does_not_exist(self):
        driver = self._given_driver(404)
        self._storage.__dict__['_driver'] = driver

        result = self._storage.delete_if_match('resource', '"version-1"')

        self.assertFalse(result)

    def test_returns_false_when_etag_does_not_match_during_delete(self):
        driver = self._given_driver(412)
        self._storage.__dict__['_driver'] = driver

        result = self._storage.delete_if_match('resource', '"old-version"')

        self.assertFalse(result)

    def test_rejects_empty_etag_for_delete(self):
        with self.assertRaises(ValueError):
            self._storage.delete_if_match('resource', '')

    def test_raises_for_unexpected_delete_http_status(self):
        driver = self._given_driver(500)
        self._storage.__dict__['_driver'] = driver

        with self.assertRaises(LibcloudError):
            self._storage.delete_if_match('resource', '"version-1"')

    def test_uses_real_azure_connection_and_signs_conditional_request(self):
        mock_http = AzureConditionalBlobMockHttp
        mock_http.status = 201
        mock_http.requests = []

        with patch.object(AzureBlobsConnection, 'conn_class', mock_http):
            storage = AzureConditionalBlobStorage(
                account='testaccount',
                key=b64encode(b'test-secret-key').decode('ascii'),
                container='container',
                provider='AZURE_BLOBS',
            )

            driver = storage._driver

            client = Mock()
            client._wrapped = Container(
                name='container',
                extra={},
                driver=driver,
            )
            storage.__dict__['_client'] = client

            result = storage.create_if_absent('resource', b'payload')

        self.assertTrue(result)
        self.assertEqual(len(mock_http.requests), 1)

        request = mock_http.requests[0]
        self.assertEqual(request['method'], 'PUT')
        self.assertTrue(request['url'].endswith('/container/resource'))
        self.assertEqual(request['body'], b'payload')

        headers = {
            key.lower(): value
            for key, value in request['headers'].items()
        }

        self.assertEqual(headers['if-none-match'], '*')
        self.assertEqual(headers['x-ms-blob-type'], 'BlockBlob')
        self.assertEqual(headers['content-length'], '7')
        self.assertIn('authorization', headers)
        self.assertTrue(headers['authorization'].startswith('SharedKey '))
        self.assertIn('x-ms-date', headers)
        self.assertIn('x-ms-version', headers)

    def test_reads_blob_and_etag_using_real_azure_connection(self):
        mock_http = AzureConditionalBlobMockHttp
        mock_http.status = 200
        mock_http.response_body = 'payload'
        mock_http.response_headers = {'ETag': '"version-1"'}
        mock_http.requests = []

        with patch.object(AzureBlobsConnection, 'conn_class', mock_http):
            storage = AzureConditionalBlobStorage(
                account='testaccount',
                key=b64encode(b'test-secret-key').decode('ascii'),
                container='container',
                provider='AZURE_BLOBS',
            )

            driver = storage._driver

            client = Mock()
            client._wrapped = Container(
                name='container',
                extra={},
                driver=driver,
            )
            storage.__dict__['_client'] = client

            result = storage.read_with_etag('resource')

        self.assertEqual(result, (b'payload', '"version-1"'))
        self.assertEqual(len(mock_http.requests), 1)

        request = mock_http.requests[0]
        self.assertEqual(request['method'], 'GET')
        self.assertTrue(request['url'].endswith('/container/resource'))

        headers = {
            key.lower(): value
            for key, value in request['headers'].items()
        }

        self.assertIn('authorization', headers)
        self.assertTrue(headers['authorization'].startswith('SharedKey '))
        self.assertIn('x-ms-date', headers)
        self.assertIn('x-ms-version', headers)

    def test_replaces_blob_with_etag_using_real_azure_connection(self):
        mock_http = AzureConditionalBlobMockHttp
        mock_http.status = 201
        mock_http.response_body = ''
        mock_http.response_headers = {}
        mock_http.requests = []

        with patch.object(AzureBlobsConnection, 'conn_class', mock_http):
            storage = AzureConditionalBlobStorage(
                account='testaccount',
                key=b64encode(b'test-secret-key').decode('ascii'),
                container='container',
                provider='AZURE_BLOBS',
            )

            driver = storage._driver

            client = Mock()
            client._wrapped = Container(
                name='container',
                extra={},
                driver=driver,
            )
            storage.__dict__['_client'] = client

            result = storage.replace_if_match(
                'resource',
                b'updated payload',
                '"version-1"',
            )

        self.assertTrue(result)
        self.assertEqual(len(mock_http.requests), 1)

        request = mock_http.requests[0]
        self.assertEqual(request['method'], 'PUT')
        self.assertTrue(request['url'].endswith('/container/resource'))
        self.assertEqual(request['body'], b'updated payload')

        headers = {
            key.lower(): value
            for key, value in request['headers'].items()
        }

        self.assertEqual(headers['if-match'], '"version-1"')
        self.assertEqual(headers['x-ms-blob-type'], 'BlockBlob')
        self.assertEqual(headers['content-length'], '15')
        self.assertIn('authorization', headers)
        self.assertTrue(headers['authorization'].startswith('SharedKey '))
        self.assertIn('x-ms-date', headers)
        self.assertIn('x-ms-version', headers)

    def test_deletes_blob_with_etag_using_real_azure_connection(self):
        mock_http = AzureConditionalBlobMockHttp
        mock_http.status = 202
        mock_http.response_body = ''
        mock_http.response_headers = {}
        mock_http.requests = []

        with patch.object(AzureBlobsConnection, 'conn_class', mock_http):
            storage = AzureConditionalBlobStorage(
                account='testaccount',
                key=b64encode(b'test-secret-key').decode('ascii'),
                container='container',
                provider='AZURE_BLOBS',
            )

            driver = storage._driver

            client = Mock()
            client._wrapped = Container(
                name='container',
                extra={},
                driver=driver,
            )
            storage.__dict__['_client'] = client

            result = storage.delete_if_match('resource', '"version-1"')

        self.assertTrue(result)
        self.assertEqual(len(mock_http.requests), 1)

        request = mock_http.requests[0]
        self.assertEqual(request['method'], 'DELETE')
        self.assertTrue(request['url'].endswith('/container/resource'))

        headers = {
            key.lower(): value
            for key, value in request['headers'].items()
        }

        self.assertEqual(headers['if-match'], '"version-1"')
        self.assertIn('authorization', headers)
        self.assertTrue(headers['authorization'].startswith('SharedKey '))
        self.assertIn('x-ms-date', headers)
        self.assertIn('x-ms-version', headers)


class AzureTextStorageTests(TestCase):

    def test_stores_fetches_and_deletes_text(self):
        resource_id, expected_content = 'id1', 'some content'

        self._storage.store_text(resource_id, expected_content)
        actual_content = self._storage.fetch_text(resource_id)

        self.assertEqual(actual_content, expected_content)

        self._storage.delete(resource_id)
        with self.assertRaises(ObjectDoesNotExistError):
            self._storage.fetch_text(resource_id)

    def test_list(self):
        self._storage.store_text('resource1', 'a')
        self._storage.store_text('resource2.txt.gz', 'b')
        self._storage.store_text('pa.th/to/re.sou.rce.txt.gz', 'b')
        self.assertEqual(sorted(self._storage.iter()), sorted(['resource1', 'resource2', 'pa.th/to/re.sou.rce']))

        self._storage.delete('resource2')
        self._storage.delete('pa.th/to/re.sou.rce')
        self.assertEqual(sorted(self._storage.iter()), sorted(['resource1']))

    def test_list_with_prefix(self):
        self._storage.store_text('one/a', 'a')
        self._storage.store_text('one/b.txt.gz', 'b')
        self._storage.store_text('two/c.txt.gz', 'c')
        self._storage.store_text('two/d', 'd')
        self._storage.store_text('two/e', 'e')
        self._storage.store_text('f', 'f')
        self.assertEqual(sorted(self._storage.iter('one/')), sorted(['a', 'b']))
        self.assertEqual(sorted(self._storage.iter('two/')), sorted(['c', 'd', 'e']))

    def test_ensure_exists(self):
        self.assertFalse(isdir(join(self._folder, self._container)))
        self._storage.ensure_exists()
        self.assertTrue(isdir(join(self._folder, self._container)))

    def test_handles_race_condition_when_creating_container(self):
        with patch.object(self._storage, '_driver', new_callable=PropertyMock) as driver:
            container = {'get_was_called': False}

            # noinspection PyUnusedLocal
            def get_container(*args, **kwargs):
                if not container['get_was_called']:
                    container['get_was_called'] = True
                    # noinspection PyTypeChecker
                    raise ContainerDoesNotExistError(None, driver, self._container)

                return container

            # noinspection PyTypeChecker
            driver.create_container.side_effect = throw(ContainerAlreadyExistsError(None, driver, self._container))
            driver.get_container.side_effect = get_container

            self.assertIs(self._storage._client._wrapped, container)

    def setUp(self):
        self._folder = mkdtemp()
        self._container = 'container'
        self._storage = AzureTextStorage(
            account=self._folder,
            key='key',
            container=self._container,
            provider='LOCAL',
        )

    def tearDown(self):
        rmtree(self._folder)


class AzureTextStorageCaseInsensitiveTests(TestCase):

    def test_stores_fetches_and_deletes_text(self):
        self._storage.store_text('iD1', 'some content')
        actual_content = self._storage.fetch_text('Id1')

        self.assertEqual(actual_content, 'some content')

        self._storage.delete('id1')
        with self.assertRaises(ObjectDoesNotExistError):
            self._storage.fetch_text('id1')

    def test_list_with_prefix(self):
        self._storage.store_text('One/a', 'a')
        self._storage.store_text('one/b.txt.gz', 'b')
        self._storage.store_text('tWo/c.txt.gz', 'c')
        self._storage.store_text('twO/d', 'd')
        self._storage.store_text('two/e', 'e')
        self._storage.store_text('f', 'f')
        self.assertEqual(sorted(self._storage.iter('one/')), sorted(['a', 'b']))
        self.assertEqual(sorted(self._storage.iter('two/')), sorted(['c', 'd', 'e']))

    def setUp(self):
        self._folder = mkdtemp()
        self._container = 'container'
        self._storage = AzureTextStorage(
            account=self._folder,
            key='key',
            container=self._container,
            provider='LOCAL',
            case_sensitive=False,
        )

    def tearDown(self):
        rmtree(self._folder)


class AzureFileStorageTests(TestCase):

    def test_stores_fetches_and_deletes_file(self):
        resource_id, expected_content = 'id1', 'some content'
        self._given_file(resource_id, expected_content)

        actual_path = self._storage.fetch_file(resource_id)

        self.assertFileContains(actual_path, expected_content)

        self._storage.delete(resource_id)
        with self.assertRaises(ObjectDoesNotExistError):
            self._storage.fetch_file(resource_id)

        self._storage.delete(resource_id)

    def assertFileContains(self, path: str, content: str):
        with open(path, encoding='utf-8') as fobj:
            self.assertEqual(fobj.read(), content)

    def _given_file(self, resource_id: str, expected_content: str):
        with NamedTemporaryFile('w', encoding='utf-8', delete=False) as fobj:
            fobj.write(expected_content)
            fobj.seek(0)
            self._storage.store_file(resource_id, fobj.name)
            self._extra_files.add(fobj.name)

    def setUp(self):
        self._folder = mkdtemp()
        self._container = 'container'
        self._storage = AzureFileStorage(
            account=self._folder,
            key='key',
            container=self._container,
            provider='LOCAL',
        )
        self._extra_files = set()

    def tearDown(self):
        rmtree(self._folder)
        for path in self._extra_files:
            remove(path)


class AzureObjectsStorageTests(TestCase):

    def test_fetches_jsonl_objects(self):
        resource_id = '3d2bfa80-18f7-11e7-93ae-92361f002671.tar.gz'
        name = 'file'
        lines = b'{"foo":"bar"}\n{"baz":[1,2,3]}'
        self._given_resource(resource_id, name, lines)

        objs = list(self._storage.fetch_objects(resource_id, (name, from_jsonl_bytes)))

        self.assertEqual(objs, [{'foo': 'bar'}, {'baz': [1, 2, 3]}])

    def test_fetches_missing_file(self):
        with self.assertRaises(ObjectDoesNotExistError):
            list(self._storage.fetch_objects('missing', ('file', from_jsonl_bytes)))

    def test_fetches_missing_archive_member(self):
        resource_id = '3d2bfa80-18f7-11e7-93ae-92361f002671.tar.gz'
        name = 'file'
        lines = b'{"foo":"bar"}\n{"baz":[1,2,3]}'
        self._given_resource(resource_id, name, lines)

        with self.assertRaises(ObjectDoesNotExistError):
            list(self._storage.fetch_objects(resource_id, ('missing-tar', from_jsonl_bytes)))

    def test_fetches_json_objects(self):
        resource_id = '3d2bfa80-18f7-11e7-93ae-92361f002671.tar.gz'
        name = 'file'
        lines = b'{"emails":[\n{"foo":"bar"},\n{"baz":[1,2,3]}\n]}'
        self._given_resource(resource_id, name, lines)

        objs = list(self._storage.fetch_objects(resource_id, (name, from_jsonl_bytes)))

        self.assertEqual(objs, [{'foo': 'bar'}, {'baz': [1, 2, 3]}])

    def test_handles_corrupted_jsonl_entries(self):
        resource_id = '3d2bfa80-18f7-11e7-93ae-92361f002671.tar.gz'
        name = 'file'
        lines = b'{"foo":"bar"}\n{"corrupted":1,]}\n{"baz":[1,2,3]}'
        self._given_resource(resource_id, name, lines)

        objs = list(self._storage.fetch_objects(resource_id, (name, from_jsonl_bytes)))

        self.assertEqual(objs, [{'foo': 'bar'}, {'baz': [1, 2, 3]}])

    def test_stores_objects(self):
        name = 'file'
        objs = [{'foo': 'bar'}, {'baz': [1, 2, 3]}]

        resource_id = self._storage.store_objects((name, objs, to_jsonl_bytes))

        self.assertIsNotNone(resource_id)
        self.assertContainerHasNumFiles(1, suffix='.tar.zstd')

    def test_stores_objects_with_explicit_compression(self):
        name = 'file'
        objs = [{'foo': 'bar'}, {'baz': [1, 2, 3]}]

        resource_id = self._storage.store_objects((name, objs, to_jsonl_bytes), 'gz')

        self.assertIsNotNone(resource_id)
        self.assertContainerHasNumFiles(1, suffix='.tar.gz')

    def test_does_not_create_file_without_objects(self):
        name = 'file'
        objs = []

        resource_id = self._storage.store_objects((name, objs, to_jsonl_bytes), 'gz')

        self.assertIsNone(resource_id)
        self.assertContainerHasNumFiles(0)

    def test_deletes_objects(self):
        name = 'file'
        objs = [{'foo': 'bar'}, {'baz': [1, 2, 3]}]

        resource_id = self._storage.store_objects((name, objs, to_jsonl_bytes))
        self._storage.delete(resource_id)

        self.assertContainerHasNumFiles(0)

    def assertContainerHasNumFiles(self, count: int, suffix: str = ''):
        container_files = listdir(join(self._folder, self._container))
        matches = [entry for entry in container_files if entry.endswith(suffix)]

        self.assertEqual(
            len(matches),
            count,
            (
                f'Container does not have {count} files ending with "{suffix}", '
                f'all files in container are: {", ".join(container_files)}'
            ),
        )

    def _given_resource(self, resource_id: str, name: str, lines: bytes):
        client = self._storage._file_storage._client
        mode = 'w:' + Path(resource_id).suffix[1:]
        with removing(create_tempfilename(resource_id)) as buffer_path:
            with tarfile_open(buffer_path, mode) as archive:
                tarinfo = TarInfo(name)
                tarinfo.size = len(lines)
                archive.addfile(tarinfo, BytesIO(lines))
            client.upload_object(buffer_path, resource_id)

    def setUp(self):
        self._folder = mkdtemp()
        self._container = 'container'
        mkdir(join(self._folder, self._container))
        self._storage = AzureObjectsStorage(
            file_storage=AzureFileStorage(
                account=self._folder,
                key='unused',
                container=self._container,
                provider='LOCAL',
            ),
            resource_id_source=NewGuid(0),
        )

    def tearDown(self):
        rmtree(self._folder)


class AzureObjectStorageTests(TestCase):

    def test_roundtrip(self):
        given = {'a': 1}
        resource_id = '123'

        self._storage.store_object(resource_id, given)
        actual = self._storage.fetch_object(resource_id)

        self.assertEqual(given, actual)

    def setUp(self):
        self._folder = mkdtemp()
        self._container = 'container'
        mkdir(join(self._folder, self._container))
        self._storage = AzureObjectStorage(
            account=self._folder,
            key='unused',
            container=self._container,
            provider='LOCAL',
        )

    def tearDown(self):
        rmtree(self._folder)
