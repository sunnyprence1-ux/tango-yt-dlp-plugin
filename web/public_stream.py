"""Public HLS URLs backed by the Tango extractor's authenticated relay."""
import re
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

# Running `python web/recorder.py` puts web/ on sys.path, not the repo root.
# Import the plugin before yt_dlp installs its plugin finder, which otherwise
# rejects the yt_dlp_plugins namespace.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from yt_dlp_plugins.extractor.tango import ACTIVE_HLS_RELAYS  # noqa: E402
from yt_dlp import YoutubeDL  # noqa: E402

_LOOPBACK_OPENER = build_opener(ProxyHandler({}))


class _LoopbackRelay:
    """Adapter for a relay URL returned by a separately loaded extractor."""

    def __init__(self, master_url):
        self.master_url = master_url
        parts = urlsplit(master_url)
        self.base = f'{parts.scheme}://{parts.netloc}'
        self.master_path = parts.path + (f'?{parts.query}' if parts.query else '')

    def fetch(self, path):
        request = Request(self.base + path, headers={'Accept': '*/*'})
        try:
            with _LOOPBACK_OPENER.open(request, timeout=30) as response:
                return (response.status, response.headers.get('Content-Type') or 'text/plain',
                        response.read())
        except Exception as error:  # noqa: BLE001
            raise RuntimeError(f'Tango relay is unavailable: {error}') from error


class PublicStreamManager:
    """Keep one yt-dlp relay alive for each requested Tango username."""

    def __init__(self):
        self.lock = threading.RLock()
        self.sessions = {}

    def _session(self, name):
        with self.lock:
            current = self.sessions.get(name)
            if current:
                return current
            ydl = YoutubeDL({
                'quiet': True,
                'no_warnings': True,
                'ignoreconfig': True,
                'socket_timeout': 30,
            })
            info = ydl.extract_info(f'https://www.tango.me/@{name}', download=False)
            relay = ACTIVE_HLS_RELAYS.get(info.get('id'))
            if relay is None:
                for item in info.get('formats') or []:
                    candidate = item.get('url') or ''
                    if urlsplit(candidate).hostname in {'127.0.0.1', 'localhost'}:
                        relay = _LoopbackRelay(candidate)
                        break
            if relay is None:
                ydl.close()
                raise RuntimeError('Tango did not return a live HLS stream')
            session = {'ydl': ydl, 'relay': relay, 'master': relay.master_path}
            self.sessions[name] = session
            return session

    @staticmethod
    def _public_playlist(body, prefix):
        text = body.decode('utf-8', 'replace')

        def replace_uri(match):
            value = match.group(2)
            parts = urlsplit(value)
            if parts.hostname in {'127.0.0.1', 'localhost'} or value.startswith('/'):
                path = parts.path or '/'
                if parts.query:
                    path += '?' + parts.query
                return match.group(1) + prefix + path + match.group(3)
            return match.group(0)

        text = re.sub(r'(#EXT-X-(?:MAP|KEY):[^\n]*?URI=")([^"]+)(")', replace_uri, text)
        lines = []
        for line in text.splitlines():
            if line and not line.startswith('#'):
                parts = urlsplit(line)
                if parts.hostname in {'127.0.0.1', 'localhost'} or line.startswith('/'):
                    line = prefix + (parts.path or '/')
                    if parts.query:
                        line += '?' + parts.query
            lines.append(line)
        return ('\n'.join(lines) + '\n').encode()

    def fetch(self, name, subpath=''):
        session = self._session(name)
        relay = session['relay']
        path = session['master'] if not subpath else '/' + subpath.lstrip('/')
        if '?' in subpath:
            path = '/' + subpath.lstrip('/')
        status, content_type, body = relay.fetch(path)
        if body.lstrip().startswith(b'#EXTM3U'):
            body = self._public_playlist(body, f'/stream/{name}')
            content_type = 'application/vnd.apple.mpegurl'
        return status, content_type, body

