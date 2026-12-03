"""Explicit API routing bypasses system proxies and records the selected route."""

from contextlib import contextmanager
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from test_generation import http_fixture
from oaimathdistill.generation.backends import ChatBackend


def reply(label):
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'route': label})}}]}


class ProxyRoutingTests(unittest.TestCase):
    @contextmanager
    def routes(self, *, credentials=False, bypass=False, forbid_discovery=False):
        with http_fixture(reply('target')) as (target, target_calls), http_fixture(reply('proxy')) as (proxy, proxy_calls):
            endpoint = urlsplit(target)
            proxy_endpoint = urlsplit(proxy)
            userinfo = 'fixture-user:fixture-password@' if credentials else ''
            proxy_url = f'http://{userinfo}{proxy_endpoint.hostname}:{proxy_endpoint.port}'
            original = socket.getaddrinfo

            def resolve(host, *args, **kwargs):
                return original('127.0.0.1' if host == 'routing-api.example' else host, *args, **kwargs)

            discovery = AssertionError('Direct mode must not discover system proxies') if forbid_discovery else None
            with patch('socket.getaddrinfo', side_effect=resolve), patch('urllib.request.getproxies',
                    return_value={'http': proxy_url}, side_effect=discovery), patch('urllib.request.proxy_bypass', return_value=bypass):
                yield f'http://routing-api.example:{endpoint.port}/v1', target_calls, proxy_calls

    def call(self, url, folder, **settings):
        return ChatBackend({'base_url': url, 'model': 'fixture', **settings}).complete('Routing fixture.', {}, folder, folder)

    def test_explicit_direct_reaches_target_even_with_a_system_proxy(self):
        with tempfile.TemporaryDirectory() as temporary, self.routes(forbid_discovery=True) as (url, target, proxy):
            folder = Path(temporary)
            self.assertEqual(self.call(url, folder, proxy_mode='direct'), {'route': 'target'})
            self.assertEqual(len(target), 1)
            self.assertEqual(proxy, [])
            route = json.loads((folder / 'http_request.json').read_text())['routing']
            self.assertEqual(route['effective_route'], 'direct')
            self.assertEqual(route['reason'], 'explicit_direct')

    def test_default_system_mode_reaches_configured_proxy_and_hides_userinfo(self):
        with tempfile.TemporaryDirectory() as temporary, self.routes(credentials=True) as (url, target, proxy):
            folder = Path(temporary)
            self.assertEqual(self.call(url, folder), {'route': 'proxy'})
            self.assertEqual(target, [])
            self.assertEqual(len(proxy), 1)
            saved = (folder / 'http_request.json').read_text()
            self.assertNotIn('fixture-user', saved)
            self.assertNotIn('fixture-password', saved)
            route = json.loads(saved)['routing']
            self.assertEqual(route['effective_route'], 'proxy')
            self.assertEqual(route['proxy']['host'], '127.0.0.1')

    def test_system_bypass_reaches_target_without_changing_mode(self):
        with tempfile.TemporaryDirectory() as temporary, self.routes(bypass=True) as (url, target, proxy):
            folder = Path(temporary)
            self.assertEqual(self.call(url, folder, proxy_mode='system'), {'route': 'target'})
            self.assertEqual(len(target), 1)
            self.assertEqual(proxy, [])
            self.assertEqual(json.loads((folder / 'http_request.json').read_text())['routing']['reason'], 'system_bypass')

    def test_loopback_always_avoids_proxy_discovery(self):
        with tempfile.TemporaryDirectory() as temporary, http_fixture(reply('target')) as (url, calls):
            with patch('urllib.request.getproxies', side_effect=AssertionError('Unexpected discovery')):
                folder = Path(temporary)
                self.assertEqual(self.call(url, folder, proxy_mode='system'), {'route': 'target'})
                self.assertEqual(len(calls), 1)
                self.assertEqual(json.loads((folder / 'http_request.json').read_text())['routing']['reason'], 'loopback')

    def test_invalid_modes_and_provider_extra_override_fail_before_network(self):
        for value in ('automatic', True, None, {}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'proxy_mode'):
                ChatBackend({'base_url': 'https://models.example.invalid', 'model': 'fixture', 'proxy_mode': value})
        with self.assertRaisesRegex(ValueError, 'extra cannot override'):
            ChatBackend({'base_url': 'https://models.example.invalid', 'model': 'fixture', 'extra': {'proxy_mode': 'direct'}})
