"""Calls the container the way Caddy would (see run.sh)."""

import http.client
import io
import json
import os
import struct
import urllib.parse

SITE = "notes.example.com"
PROXY = {
    "Host": SITE,
    "X-Forwarded-Host": SITE,
    "X-Forwarded-Proto": "https",
    "X-Forwarded-For": "100.64.0.7",
}


def call(method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("afterword", 8080, timeout=600)
    conn.request(method, path, body=body, headers={**PROXY, **(headers or {})})
    resp = conn.getresponse()
    return resp.status, resp.headers, resp.read()


status, headers, body = call("GET", "/healthz")
assert (status, json.loads(body)) == (200, {"status": "ok"}), (status, body)
assert "default-src 'self'" in headers["Content-Security-Policy"]
other = {"Host": "other.example.org", "X-Forwarded-Host": "other.example.org"}
assert call("GET", "/healthz", headers=other)[0] == 400
assert call("GET", "/")[0] == 302  # to the login page

# An https Origin is only accepted if X-Forwarded-Proto was believed.
status, headers, body = call(
    "POST",
    "/login",
    urllib.parse.urlencode({"password": os.environ["PASSWORD"]}),
    {"Content-Type": "application/x-www-form-urlencoded", "Origin": f"https://{SITE}"},
)
assert status == 302, (status, body[:300])
cookie = headers["Set-Cookie"]
assert "Secure" in cookie and "HttpOnly" in cookie, cookie
session = {"Cookie": cookie.split(";")[0], "Origin": f"https://{SITE}"}
for page in ("/", "/lectures", "/notes", "/todos", "/calendar", "/upload"):
    assert call("GET", page, headers=session)[0] == 200, page

# 100 MB of silence: bigger than the 64 MB tmpfs, so this only works if
# uploads are buffered on the data volume. Also runs ffmpeg.
pcm = 100 * 1024 * 1024
wav = b"RIFF" + struct.pack("<I", 36 + pcm) + b"WAVEfmt "
wav += struct.pack("<IHHIIHH", 16, 1, 1, 22050, 44100, 2, 16) + b"data" + struct.pack("<I", pcm)
form = io.BytesIO()
form.write(b'--x\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n')
form.write(b"Content-Type: audio/wav\r\n\r\n" + wav)
form.write(bytes(pcm))
form.write(b"\r\n--x--\r\n")
status, _, body = call(
    "POST",
    "/api/v1/uploads/audio",
    form.getvalue(),
    {**session, "Content-Type": "multipart/form-data; boundary=x"},
)
assert status in (200, 201), (status, body[:500])
reply = json.loads(body)
print("uploaded:", reply)
status, _, page = call("GET", reply["redirect_url"], headers=session)
assert status == 200, status

status, _, body = call("GET", "/api/v1/sessions", headers=session)
listing = json.loads(body)
items = listing.get("sessions", listing.get("items"))
session_id = items[0]["id"]
status, headers, audio = call(
    "GET", f"/api/v1/sessions/{session_id}/audio", headers={**session, "Range": "bytes=0-99"}
)
assert status == 206 and len(audio) == 100, status
print("ok")
