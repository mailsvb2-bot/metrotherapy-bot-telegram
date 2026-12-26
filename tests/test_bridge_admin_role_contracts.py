"""Legacy authorization UI uses canonical role and permission registries."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from handlers import admin_inline_roles as role_ui, admin_inline_perms as perm_ui
from handlers.admin_inline_common import AdminCtx
from services import roles, admin_permissions


@pytest.fixture
def staff_ui(monkeypatch):
    owner=AdminCtx(uid=70001,roles={'admin'},staff_kb=None,is_superadmin=True,allowed_perms=None)
    outsider=AdminCtx(uid=70002,roles={'support'},staff_kb=None,is_superadmin=False,allowed_perms=set())
    state=SimpleNamespace(clear=AsyncMock(),set_state=AsyncMock())
    cb=SimpleNamespace(message=None)
    edit=AsyncMock(); answer=AsyncMock()
    for module in (role_ui,perm_ui):
        monkeypatch.setattr(module,'safe_edit_admin',edit)
        monkeypatch.setattr(module,'safe_answer_callback',answer)
    monkeypatch.setattr(role_ui,'ADMIN_IDS',[owner.uid])
    return owner,outsider,state,cb,edit,answer


@pytest.mark.asyncio
async def test_role_management_authority_and_actual_roundtrip(staff_ui,monkeypatch):
    owner,outsider,state,cb,edit,answer=staff_ui; uid=70003
    data=['admin:roles:menu','admin:roles:list','admin:roles:pick','admin:roles:user:70003','admin:roles:toggle:70003:support','admin:roles:by_role','admin:roles:role:support','admin:roles:grant','admin:roles:revoke']
    for command in data:
        assert await role_ui.handle(cb,state,command,outsider)
    assert answer.await_count==len(data) and not roles.user_roles(uid) and not edit.await_count and not state.clear.await_count
    assert await role_ui.handle(cb,state,'admin:roles:menu',owner)
    assert await role_ui.handle(cb,state,'admin:roles:pick',owner)
    assert await role_ui.handle(cb,state,'admin:roles:user:invalid',owner)
    assert await role_ui.handle(cb,state,'admin:roles:toggle:bad:support',owner)
    assert await role_ui.handle(cb,state,'admin:roles:toggle:70003',owner)
    assert await role_ui.handle(cb,state,'admin:roles:toggle:70003:support',owner)
    assert roles.user_roles(uid)=={'support'}
    assert await role_ui.handle(cb,state,'admin:roles:role:support',owner)
    assert str(uid) in edit.await_args.args[2]
    assert await role_ui.handle(cb,state,'admin:roles:toggle:70003:support',owner)
    assert not roles.user_roles(uid)
    assert await role_ui.handle(cb,state,'admin:roles:role:support',owner)
    assert 'никому' in edit.await_args.args[2]
    assert await role_ui.handle(cb,state,'admin:roles:toggle:70003:unknown-invalid',owner)
    assert answer.await_args.kwargs['show_alert'] is True
    assert await role_ui.handle(cb,state,'admin:roles:by_role',owner)
    assert await role_ui.handle(cb,state,'admin:roles:grant',owner)
    assert await role_ui.handle(cb,state,'admin:roles:revoke',owner)
    assert state.set_state.await_count==2
    assert await role_ui.handle(cb,state,'unrelated',owner) is False


@pytest.mark.asyncio
async def test_permission_management_owner_checks_and_real_toggle(staff_ui,monkeypatch):
    owner,outsider,state,cb,edit,answer=staff_ui; uid=70004
    permission=admin_permissions.PERMS[0].perm
    commands=['admin:perms',f'admin:perms:user:{uid}',f'admin:perms:toggle:{uid}:{permission}','admin:add_admin',f'admin:add_admin_role:admin:{uid}']
    for command in commands:
        assert await perm_ui.handle(cb,state,command,outsider)
    assert answer.await_count==len(commands) and not roles.user_roles(uid) and not edit.await_count
    assert await perm_ui.handle(cb,state,'admin:perms',owner)
    assert await perm_ui.handle(cb,state,'admin:perms:user:bad',owner)
    assert await perm_ui.handle(cb,state,'admin:perms:toggle:bad:perm',owner)
    assert await perm_ui.handle(cb,state,'admin:perms:toggle:70004',owner)
    assert await perm_ui.handle(cb,state,'admin:add_admin_role:admin:noid',owner)
    assert await perm_ui.handle(cb,state,'admin:add_admin_role:admin',owner)
    assert await perm_ui.handle(cb,state,f'admin:add_admin_role:invalid:{uid}',owner)
    assert answer.await_args.kwargs['show_alert'] is True
    assert await perm_ui.handle(cb,state,f'admin:add_admin_role:admin:{uid}',owner)
    assert roles.user_roles(uid)=={'admin'}
    assert await perm_ui.handle(cb,state,'admin:perms',owner)
    assert await perm_ui.handle(cb,state,f'admin:perms:user:{uid}',owner)
    assert admin_permissions.get_allowed_perms(uid) is None
    assert await perm_ui.handle(cb,state,f'admin:perms:toggle:{uid}:{permission}',owner)
    allowed=admin_permissions.get_allowed_perms(uid)
    assert allowed is not None and permission not in allowed
    assert await perm_ui.handle(cb,state,f'admin:perms:toggle:{uid}:{permission}',owner)
    assert permission in admin_permissions.get_allowed_perms(uid)
    assert await perm_ui.handle(cb,state,'admin:add_admin',owner)
    assert await perm_ui.handle(cb,state,'unrelated',owner) is False
