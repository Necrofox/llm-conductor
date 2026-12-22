"""Win32 security descriptors for private creation and exact ACL preservation."""
import ctypes as ct
import os
import sys
from ctypes import wintypes as wt
from functools import lru_cache
from typing import Any, Mapping

from llm_conductor.constants import (
    PRIVATE_WINDOWS_DACL,
    PRIVATE_WINDOWS_DIRECTORY_DACL,
    WINDOWS_CREATE_NEW,
    WINDOWS_FILE_ATTRIBUTE_NORMAL,
    WINDOWS_GENERIC_RW,
    WINDOWS_INHERIT_DACL,
    WINDOWS_PROTECT_DACL,
    WINDOWS_SECURITY_DACL,
    WINDOWS_SECURITY_GROUP,
    WINDOWS_SECURITY_OWNER,
    WINDOWS_SECURITY_REVISION,
    WINDOWS_TOKEN_OWNER,
    WINDOWS_TOKEN_QUERY,
    WINDOWS_TOKEN_USER,
)

if sys.platform == 'win32':
    import msvcrt

    _kernel = ct.WinDLL('kernel32', use_last_error=True)
    _security = ct.WinDLL('advapi32', use_last_error=True)
    _kernel.CreateFileW.restype = wt.HANDLE
    _kernel.GetCurrentProcess.restype = wt.HANDLE


    class _Attributes(ct.Structure):
        _fields_ = [('length', wt.DWORD), ('descriptor', wt.LPVOID), ('inherit', wt.BOOL)]


    def _check(result: Any) -> None:
        if not result:
            raise ct.WinError(ct.get_last_error())


    def _sid(pointer: ct.c_void_p) -> str:
        text = wt.LPWSTR()
        _check(_security.ConvertSidToStringSidW(pointer, ct.byref(text)))
        try:
            return str(text.value)
        finally:
            _kernel.LocalFree(text)


    def _token_sid(information_class: int) -> str:
        token = wt.HANDLE()
        process = wt.HANDLE(_kernel.GetCurrentProcess())
        _check(_security.OpenProcessToken(process, WINDOWS_TOKEN_QUERY, ct.byref(token)))
        try:
            size = wt.DWORD()
            _security.GetTokenInformation(token, information_class, None, 0, ct.byref(size))
            buffer = ct.create_string_buffer(size.value)
            _check(_security.GetTokenInformation(token, information_class, buffer, size, ct.byref(size)))
            return _sid(ct.c_void_p.from_buffer(buffer))
        finally:
            _kernel.CloseHandle(token)


    @lru_cache(maxsize=1)
    def account() -> str:
        """Return the SID of the account running this process."""
        return _token_sid(WINDOWS_TOKEN_USER)


    def default_owner() -> str:
        """Return the owner SID Windows assigns to objects created by this token."""
        return _token_sid(WINDOWS_TOKEN_OWNER)


    def _descriptor(text: str) -> ct.c_void_p:
        descriptor = ct.c_void_p()
        _check(_security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            text, WINDOWS_SECURITY_REVISION, ct.byref(descriptor), None))
        return descriptor


    def _dacl_text(descriptor: Any) -> str:
        text = wt.LPWSTR()
        _check(_security.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, WINDOWS_SECURITY_REVISION, WINDOWS_SECURITY_DACL, ct.byref(text), None))
        try:
            return str(text.value)
        finally:
            _kernel.LocalFree(text)


    @lru_cache(maxsize=1)
    def _private_aces(sid: str) -> frozenset[str]:
        # Windows can serialize a full SID as an SDDL alias (e.g. LA or SY).
        entries = set()
        for template in (PRIVATE_WINDOWS_DACL, PRIVATE_WINDOWS_DIRECTORY_DACL):
            text = template.format(sid=sid)
            entries.add(text.partition('(')[2])
            descriptor = _descriptor(text)
            try:
                entries.add(_dacl_text(descriptor).partition('(')[2])
            finally:
                _kernel.LocalFree(descriptor)
        return frozenset(entries)


    def create(path: str, *, directory: bool = False) -> int:
        """Create a new object with a protected DACL before exposing its name."""
        template = PRIVATE_WINDOWS_DIRECTORY_DACL if directory else PRIVATE_WINDOWS_DACL
        sid = account()
        # An elevated token can default to the Administrators group as owner.
        descriptor = _descriptor('O:' + sid + template.format(sid=sid))
        try:
            attributes = _Attributes(ct.sizeof(_Attributes), descriptor, False)
            if directory:
                _check(_kernel.CreateDirectoryW(path, ct.byref(attributes)))
                return -1
            handle = _kernel.CreateFileW(path, WINDOWS_GENERIC_RW, 0, ct.byref(attributes),
                                         WINDOWS_CREATE_NEW, WINDOWS_FILE_ATTRIBUTE_NORMAL, None)
            _check(handle != ct.c_void_p(-1).value)
            try:
                return msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
            except OSError:
                _kernel.CloseHandle(wt.HANDLE(handle))
                raise
        finally:
            _kernel.LocalFree(descriptor)


    def capture(path: str) -> dict[str, Any]:
        """Capture the complete DACL, inheritance control bits, owner and group."""
        size = wt.DWORD()
        parts = WINDOWS_SECURITY_OWNER | WINDOWS_SECURITY_GROUP | WINDOWS_SECURITY_DACL
        _security.GetFileSecurityW(path, parts, None, 0, ct.byref(size))
        buffer = ct.create_string_buffer(size.value)
        _check(_security.GetFileSecurityW(path, parts, buffer, size, ct.byref(size)))
        owner, group = ct.c_void_p(), ct.c_void_p()
        defaulted = wt.BOOL()
        _check(_security.GetSecurityDescriptorOwner(buffer, ct.byref(owner), ct.byref(defaulted)))
        _check(_security.GetSecurityDescriptorGroup(buffer, ct.byref(group), ct.byref(defaulted)))
        dacl = _dacl_text(buffer)
        flags = dacl.partition('(')[0]
        return {'platform': 'windows', 'owner_sid': _sid(owner), 'group_sid': _sid(group) if group else None,
                    'dacl_sddl': dacl, 'dacl_protected': 'P' in flags, 'dacl_auto_inherited': 'AI' in flags,
                    'file_attributes': os.lstat(path).st_file_attributes}


    def private(access: Mapping[str, Any]) -> bool:
        """Recognize an account-only DACL with no inherited grants."""
        sid = account()
        flags, _, entries = access['dacl_sddl'].partition('(')
        return (access['owner_sid'] == sid and access['dacl_protected']
                and flags in ('D:P', 'D:PAI', 'D:PAR', 'D:PARAI')
                and entries in _private_aces(sid))


    def apply(path: str, access: Mapping[str, Any]) -> None:
        """Reproduce the destination security descriptor on a prepared file."""
        current = capture(path)
        parts = WINDOWS_SECURITY_DACL
        parts |= WINDOWS_PROTECT_DACL if access['dacl_protected'] else WINDOWS_INHERIT_DACL
        text = access['dacl_sddl']
        # SetFileSecurity requires the request bit together with SE_DACL_AUTO_INHERITED.
        if access['dacl_auto_inherited'] and 'AR' not in text.partition('(')[0]:
            text = text.replace('AI', 'ARAI', 1)
        if current['owner_sid'] != access['owner_sid']:
            parts |= WINDOWS_SECURITY_OWNER
            text = 'O:' + access['owner_sid'] + text
        if current['group_sid'] != access['group_sid'] and access['group_sid']:
            parts |= WINDOWS_SECURITY_GROUP
            text = 'G:' + access['group_sid'] + text
        descriptor = _descriptor(text)
        try:
            _check(_security.SetFileSecurityW(path, wt.DWORD(parts), descriptor))
        finally:
            _kernel.LocalFree(descriptor)
        if current['file_attributes'] != access['file_attributes']:
            _check(_kernel.SetFileAttributesW(path, access['file_attributes']))
