"""curl_cffi session whose certificates are read by Python instead of curl.

On Windows curl opens the certificate file through the ANSI code page. The
packaged app unpacks it below %TEMP%, so a user name that code page cannot
express breaks every connection. The same file as before is used, passed as
CAINFO_BLOB; curl then ignores CAINFO altogether. That includes a ``verify``
path given to a single request: set it on the session instead.
"""

from __future__ import annotations

import ctypes
from pathlib import Path
from typing import Any

from curl_cffi import Curl, CurlOpt, curl, ffi, lib
from curl_cffi.requests import Session


class _curl_blob(ctypes.Structure):
    """struct curl_blob from curl/easy.h."""

    _fields_ = [("data", ctypes.c_char_p), ("len", ctypes.c_size_t), ("flags", ctypes.c_uint)]


class _blob_curl(Curl):
    """curl_cffi 0.16 knows the blob options but its setopt refuses them."""

    def setopt(self, option: CurlOpt, value: Any) -> int:
        if option not in (CurlOpt.CAINFO_BLOB, CurlOpt.PROXY_CAINFO_BLOB):
            return super().setopt(option, value)
        # flag 1 (CURL_BLOB_COPY): curl keeps its own copy
        blob = _curl_blob(value, len(value), 1)
        pointer = ffi.cast("void *", ctypes.addressof(blob))
        ret = lib._curl_easy_setopt(self._curl, option, pointer)
        self._check_error(ret, "setopt", option)
        return ret

    def duphandle(self) -> Curl:
        copy = super().duphandle()
        copy.__class__ = _blob_curl
        return copy


class curl_session(Session):
    """a Session for any thread; without a readable file curl reports it when used."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        # REQUESTS_CA_BUNDLE and CURL_CA_BUNDLE arrive as a path in verify
        self.ca_file = self.verify if isinstance(self.verify, str) else curl.DEFAULT_CACERT
        try:
            certificates = Path(self.ca_file).read_bytes()
        except OSError:
            return  # still verifying: curl names the file when this session is used
        if isinstance(self.verify, str):
            self.verify = True
        # a name that is no file: curl_cffi leaves the path alone, and nothing
        # would be trusted if the blob were ever lost
        unused = b"see-CAINFO_BLOB"
        self.curl_options = {
            **self.curl_options,
            CurlOpt.CAINFO: unused,
            CurlOpt.PROXY_CAINFO: unused,
            CurlOpt.CAINFO_BLOB: certificates,
            CurlOpt.PROXY_CAINFO_BLOB: certificates,
        }

    @property
    def curl(self) -> Curl:
        handle = getattr(self._local, "curl", None)
        if handle is None:  # first use in this thread
            handle = self._local.curl = _blob_curl(debug=self.debug)
        elif not isinstance(handle, _blob_curl):  # made by Session.__init__
            handle.__class__ = _blob_curl
        return handle
