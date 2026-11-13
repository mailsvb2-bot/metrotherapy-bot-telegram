"""Live MAX findings: Ogg/Opus yields HTTP 415; MP3 upload returns XML."""
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from services.messenger import provider_transport as provider
from runtime.messenger_max_sender import MaxBotSender


@pytest.mark.parametrize("body,expected", [
    (b"<retval>1</retval>", True),
    (b"<retval>0</retval>", False),
    (b"<retval>-1</retval>", False),
    (b"unrecognized", False),
])
def test_max_upload_xml_response_is_parsed_safely(monkeypatch, tmp_path: Path, body: bytes, expected: bool):
    source = tmp_path / "demo.mp3"
    source.write_bytes(b"mp3-audio")
    monkeypatch.setattr(provider, "validate_provider_upload_url", lambda url: urlsplit(url))

    class FakeResponse:
        status = 200
        reason = "OK"
        headers = {}
        def read(self):
            return body

    class FakeConnection:
        def __init__(self, *args, **kwargs):
            pass
        def putrequest(self, *args):
            pass
        def putheader(self, *args):
            pass
        def endheaders(self):
            pass
        def send(self, data):
            pass
        def getresponse(self):
            return FakeResponse()
        def close(self):
            pass

    monkeypatch.setattr(provider.http.client, "HTTPSConnection", FakeConnection)
    if expected:
        assert provider.multipart_upload("https://media.example/upload", field_name="data", path=source) == {"upload_success": True}
    else:
        with pytest.raises(ValueError):
            provider.multipart_upload("https://media.example/upload", field_name="data", path=source)


def test_max_audio_upload_reuses_preflight_token_after_xml_success():
    assert MaxBotSender._upload_payload({"token": "api-token"}, {"upload_success": True}, media_type="audio") == {"token": "api-token"}
    with pytest.raises(Exception):
        MaxBotSender._upload_payload({}, {"upload_success": True}, media_type="audio")

@pytest.mark.parametrize('provider_code,should_retry', [
    ('attachment.not.ready', True),
    ('attachment.invalid', False),
    ('invalid.parameters', False),
])
def test_max_http_400_attachment_processing_retry(monkeypatch, provider_code: str, should_retry: bool):
    import asyncio
    import io
    import json
    import urllib.error
    from services.messenger.provider_transport import ProviderPermanentHTTPError
    calls = []
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    def fake_request(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            raise ProviderPermanentHTTPError(400, provider_code=provider_code)
        return {'message':{'id':'sent'}}

    monkeypatch.setenv('APP_ENV','dev')
    monkeypatch.setenv('MAX_ATTACHMENT_RETRY_DELAYS_SEC','0.5,1')
    monkeypatch.setattr('runtime.messenger_max_sender.json_request',fake_request)
    monkeypatch.setattr('runtime.messenger_max_sender.asyncio.sleep',fake_sleep)
    sender=MaxBotSender(token='fake')
    async def attempt():
        return await sender._send_media_payload('123',text='sample',media_type='audio',media_token='token')

    if should_retry:
        assert asyncio.run(attempt()) == {'id':'sent'}
        assert len(calls)==2
        assert sleeps == [0.5]
    else:
        with pytest.raises(Exception):
            asyncio.run(attempt())
        assert len(calls)==1
        assert sleeps==[]


def test_transport_extracts_only_safe_code_from_http_400():
    import io
    import json
    import urllib.error
    from services.messenger.provider_transport import ProviderPermanentHTTPError, _with_retries

    def rejected():
        payload = json.dumps({'code': 'attachment.not.ready', 'message': 'extra diagnostic'}).encode()
        raise urllib.error.HTTPError('https://platform-api2.max.ru/messages',400,'Bad request',{},io.BytesIO(payload))

    with pytest.raises(ProviderPermanentHTTPError) as caught:
        _with_retries(rejected, retries=1)
    assert caught.value.status_code == 400
    assert caught.value.provider_code == 'attachment.not.ready'
    assert 'extra diagnostic' not in str(caught.value)
