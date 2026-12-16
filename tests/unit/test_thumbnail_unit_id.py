"""Thumbnail ID contract established by the minimized browser capture."""

import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest

from synopticon.syno import foto
from synopticon.syno.client import SynoError


def test_captured_thumbnail_uses_unit_id_instead_of_item_id(monkeypatch):
    capture = json.loads((Path(__file__).parents[2] / 'har/thumbnail_unit_id.redacted.har').read_text())
    listing, thumbnail = capture['log']['entries']
    item = json.loads(listing['response']['content']['text'])['data']['list'][0]
    query = dict(parse_qsl(urlsplit(thumbnail['request']['url']).query))
    metadata = item['additional']['thumbnail']
    assert item['id'] != metadata['unit_id']
    assert int(query['id']) == metadata['unit_id']
    assert json.loads(query['cache_key']) == metadata['cache_key']
    assert query['type'] == '"unit"'
    calls = []
    client = SimpleNamespace(api_name=lambda space, suffix: 'SYNO.Foto.' + suffix,
                             version_for=lambda *_: 2,
                             stream=lambda *args, **kwargs: calls.append((args, kwargs)) or iter([b'jpeg']))
    monkeypatch.setattr(foto, 'get_item', lambda *_args, **_kwargs: pytest.fail('Known unit ID must avoid a metadata fetch'))
    assert b''.join(foto.download_item_thumbnail(client, 'personal', item['id'], metadata['cache_key'],
                                               'sm', unit_id=metadata['unit_id'])) == b'jpeg'
    assert calls[0][1]['id'] == int(query['id'])


def test_missing_unit_id_resolves_metadata_and_uses_its_cache_key(monkeypatch):
    calls = []
    client = SimpleNamespace(api_name=lambda space, suffix: 'SYNO.Foto.' + suffix,
                             version_for=lambda *_: 2,
                             stream=lambda *args, **kwargs: calls.append(kwargs) or iter([b'jpeg']))
    monkeypatch.setattr(foto, 'get_item', lambda *_args, **_kwargs:
                        SimpleNamespace(id=101, unit_id=202, cache_key='new-key'))
    assert b''.join(foto.download_item_thumbnail(client, 'personal', 101, 'old-key')) == b'jpeg'
    assert calls[0]['id'] == 202
    assert calls[0]['cache_key'] == 'new-key'


def test_missing_unit_metadata_does_not_guess_item_id(monkeypatch):
    monkeypatch.setattr(foto, 'get_item', lambda *_args, **_kwargs:
                        SimpleNamespace(id=101, unit_id=None, cache_key='key'))
    with pytest.raises(SynoError):
        list(foto.download_item_thumbnail(None, 'personal', 101, 'key'))
