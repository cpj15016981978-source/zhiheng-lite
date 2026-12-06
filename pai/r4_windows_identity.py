"""Opt-in local Windows account reauthentication for R4, not MFA.

Credentials only pass from the native dialog to Windows LogonUserW, are never
returned to callers, logged, or persisted. Domain/UPN and service sessions are
unsupported. Compare the authenticated token SID to an explicitly enrolled
interactive process account rather than trusting an HTTP header or username.
"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
from dataclasses import dataclass
import os
import re
from typing import Protocol

from pai.r4_prior_execution_reviews import PriorExecutionReview


class WindowsCredentialBackend(Protocol):
    def interactive_sid(self) -> str | None: ...
    def reauthenticate_sid(self, title: str, detail: str) -> str | None: ...


@dataclass(frozen=True)
class WindowsRecoveryIdentity:
    enrolled_sid: str
    backend: WindowsCredentialBackend

    def operator(self, _headers: object) -> str | None:
        sid = self.backend.interactive_sid()
        return sid if sid and sid == self.enrolled_sid else None

    def verify(self, actor: str, title: str, detail: str) -> bool:
        if not actor or actor != self.enrolled_sid or self.operator(None) != actor:
            return False
        return self.backend.reauthenticate_sid(title, detail) == actor and self.operator(None) == actor


    def confirm_prior_review(self, review: PriorExecutionReview) -> bool:
        """Reauthenticate against the exact human verdict and evidence reference."""
        binding = review.binding
        if review.verdict not in {"safe_to_retry", "unsafe", "unknown"} or not all(
            isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:~-]{1,128}", value)
            for value in (binding.plan_id, binding.job_id, review.evidence_ref)
        ):
            return False
        detail = (
            f"Plan: {binding.plan_id}\nJob: {binding.job_id}\n"
            f"证据: {review.evidence_ref}\n核验结论: {review.verdict}\n"
            f"版本: {binding.job_version} / {binding.lifecycle_version} / {binding.aggregate_input_version}"
        )
        return self.verify(review.reviewer_sid, "R4 上次执行人工核验", detail)


class _CredUIInfo(C.Structure):
    _fields_ = [
        ("cbSize", W.DWORD), ("hwndParent", W.HWND), ("pszMessageText", W.LPCWSTR),
        ("pszCaptionText", W.LPCWSTR), ("hbmBanner", W.HANDLE),
    ]


def _local_account(username: str, domain: str, machine: str) -> str | None:
    # A bare name is local; do not send credentials to an AD or cloud provider.
    parts = username.split("\\")
    if len(parts) == 2 and not domain:
        domain, username = parts
    elif len(parts) != 1:
        return None
    if not username or "@" in username or (domain and domain.casefold() not in {".", machine.casefold()}):
        return None
    return username


class Win32CredentialBackend:
    """Native implementation. Importing this module never loads Windows DLLs."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise RuntimeError("Windows native credential verification is unavailable")
        kernel, auth, ui, ole = (C.WinDLL(n, use_last_error=True) for n in (
            "kernel32", "advapi32", "credui", "ole32",
        ))

        def bind(lib, name, result, *arguments):
            function = getattr(lib, name)
            function.restype = result
            function.argtypes = arguments
            return function

        pointer, dwordp, handlep = C.c_void_p, C.POINTER(W.DWORD), C.POINTER(W.HANDLE)
        self._proc = bind(kernel, "GetCurrentProcess", W.HANDLE)
        self._pid = bind(kernel, "GetCurrentProcessId", W.DWORD)
        self._session = bind(kernel, "ProcessIdToSessionId", W.BOOL, W.DWORD, dwordp)
        self._machine = bind(kernel, "GetComputerNameW", W.BOOL, W.LPWSTR, dwordp)
        self._close = bind(kernel, "CloseHandle", W.BOOL, W.HANDLE)
        self._local_free = bind(kernel, "LocalFree", W.HLOCAL, W.HLOCAL)
        self._open_token = bind(auth, "OpenProcessToken", W.BOOL, W.HANDLE, W.DWORD, handlep)
        self._token_info = bind(auth, "GetTokenInformation", W.BOOL, W.HANDLE, C.c_int, pointer, W.DWORD, dwordp)
        self._sid_string = bind(auth, "ConvertSidToStringSidW", W.BOOL, pointer, C.POINTER(pointer))
        self._logon = bind(auth, "LogonUserW", W.BOOL, W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, W.DWORD, W.DWORD, handlep)
        self._prompt = bind(ui, "CredUIPromptForWindowsCredentialsW", W.DWORD, C.POINTER(_CredUIInfo),
                            W.DWORD, dwordp, pointer, W.ULONG, C.POINTER(pointer), C.POINTER(W.ULONG),
                            C.POINTER(W.BOOL), W.DWORD)
        self._unpack = bind(ui, "CredUnPackAuthenticationBufferW", W.BOOL, W.DWORD, pointer, W.DWORD,
                             W.LPWSTR, dwordp, W.LPWSTR, dwordp, W.LPWSTR, dwordp)
        self._free = bind(ole, "CoTaskMemFree", None, pointer)

    def _sid(self, token: W.HANDLE) -> str | None:
        size = W.DWORD()
        self._token_info(token, 1, None, 0, C.byref(size))  # TokenUser
        if not size.value or size.value > 65536:
            return None
        buf = C.create_string_buffer(size.value)
        if not self._token_info(token, 1, buf, size, C.byref(size)):
            return None
        sid = C.cast(buf, C.POINTER(C.c_void_p))[0]  # TOKEN_USER begins with the SID pointer.
        text = C.c_void_p()
        if not sid or not self._sid_string(sid, C.byref(text)):
            return None
        try:
            return C.wstring_at(text)
        finally:
            self._local_free(text)

    def interactive_sid(self) -> str | None:
        session, token = W.DWORD(), W.HANDLE()
        if not self._session(self._pid(), C.byref(session)) or not session.value:
            return None
        if not self._open_token(self._proc(), 0x0008, C.byref(token)):  # TOKEN_QUERY
            return None
        try:
            return self._sid(token)
        finally:
            self._close(token)

    def reauthenticate_sid(self, title: str, detail: str) -> str | None:
        if self.interactive_sid() is None:
            return None
        info = _CredUIInfo(C.sizeof(_CredUIInfo), None, detail[:500], title[:100], None)
        packed, packed_len = C.c_void_p(), W.ULONG()
        package, save, token = W.DWORD(), W.BOOL(False), W.HANDLE()
        user, domain, password = (C.create_unicode_buffer(1024) for _ in range(3))
        size_user, size_domain, size_password = (W.DWORD(1024) for _ in range(3))
        try:
            rc = self._prompt(C.byref(info), 0, C.byref(package), None, 0,
                              C.byref(packed), C.byref(packed_len), C.byref(save), 0x1)  # GENERIC; no save checkbox
            if rc or save.value or not packed:
                return None
            if not self._unpack(0, packed, packed_len, user, C.byref(size_user),
                                domain, C.byref(size_domain), password, C.byref(size_password)):
                return None
            computer, length = C.create_unicode_buffer(256), W.DWORD(256)
            if not self._machine(computer, C.byref(length)):
                return None
            account = _local_account(user.value, domain.value, computer.value)
            if (not account or C.cast(password, C.POINTER(C.c_uint16))[0] == 0
                    or not self._logon(account, ".", password, 3, 0, C.byref(token))):
                return None  # LOGON32_LOGON_NETWORK; no impersonation.
            return self._sid(token)
        finally:
            if token:
                self._close(token)
            C.memset(C.addressof(password), 0, C.sizeof(password))
            if packed:
                if packed_len.value:
                    C.memset(packed, 0, packed_len.value)
                self._free(packed)
