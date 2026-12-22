"""Regression coverage for Windows private security descriptors."""
import ctypes as ct
import os
import sys
from ctypes import wintypes as wt

import pytest

from llm_conductor.core import access_windows

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Win32 security descriptors')


@pytest.mark.parametrize('alias', ['LA', 'SY'])
@pytest.mark.parametrize('template', ['D:P(A;;FA;;;{sid})', 'D:P(A;OICI;FA;;;{sid})', 'D:PAI(A;;FA;;;{sid})'])
def test_private_dacl_accepts_canonical_sid_aliases(monkeypatch, alias, template):
    descriptor = access_windows._descriptor('O:' + alias + 'D:P(A;;FA;;;' + alias + ')')
    owner = ct.c_void_p()
    try:
        access_windows._check(access_windows._security.GetSecurityDescriptorOwner(
            descriptor, ct.byref(owner), ct.byref(wt.BOOL())))
        sid = access_windows._sid(owner)
    finally:
        access_windows._kernel.LocalFree(descriptor)
    monkeypatch.setattr(access_windows, 'account', lambda: sid)
    dacl = template.format(sid=alias)
    access = {'owner_sid': sid, 'dacl_protected': True, 'dacl_sddl': dacl}

    assert access_windows.private(access)
    assert access_windows.private(dict(access, dacl_sddl=template.format(sid=sid)))
    assert not access_windows.private(dict(access, owner_sid='S-1-5-32-544'))
    assert not access_windows.private(dict(access, dacl_protected=False))
    assert not access_windows.private(dict(access, dacl_sddl=dacl + '(A;;FR;;;BU)'))
    assert not access_windows.private(dict(access, dacl_sddl=f'D:AI(A;;FA;;;{alias})'))
    assert not access_windows.private(dict(access, dacl_sddl=f'D:P(A;ID;FA;;;{alias})'))
    assert not access_windows.private(dict(access, dacl_sddl=f'D:P(A;;FR;;;{alias})'))


@pytest.mark.parametrize('directory', [False, True])
def test_private_creation_sets_account_owner_and_dacl(tmp_path, directory):
    path = str(tmp_path / 'private')
    descriptor = access_windows.create(path, directory=directory)
    if not directory:
        os.close(descriptor)

    access = access_windows.capture(path)
    assert access['owner_sid'] == access_windows.account()
    assert access_windows.private(access)
