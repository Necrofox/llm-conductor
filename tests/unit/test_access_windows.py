"""Regression coverage for Windows private security descriptors."""
import ctypes as ct
import os
import sys
from ctypes import wintypes as wt

import pytest

from llm_conductor.core import access_windows
from llm_conductor.core.access import require_account_owner
from llm_conductor.exceptions import FileOperationError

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


def test_legacy_owner_accepts_token_default_owner(tmp_path):
    path = tmp_path / 'released-file'
    path.write_bytes(b'old')

    assert access_windows.capture(str(path))['owner_sid'] == access_windows.default_owner()
    require_account_owner(str(path))


def test_legacy_owner_checks_token_authority_without_relaxing_private_dacl(monkeypatch):
    user = 'S-1-5-21-1-2-3-1000'
    group = 'S-1-5-32-544'
    foreign = 'S-1-5-21-1-2-3-1001'
    monkeypatch.setattr(access_windows, 'account', lambda: user)
    monkeypatch.setattr(access_windows, 'default_owner', lambda: group)
    access = {'owner_sid': user, 'dacl_protected': True, 'dacl_sddl': f'D:P(A;;FA;;;{user})'}
    monkeypatch.setattr(access_windows, 'capture', lambda path: access)

    require_account_owner('legacy')
    assert access_windows.private(access)
    access['owner_sid'] = group
    require_account_owner('legacy')
    assert not access_windows.private(access)
    access['owner_sid'] = foreign
    with pytest.raises(FileOperationError, match='Cannot verify archive authority'):
        require_account_owner('legacy')
