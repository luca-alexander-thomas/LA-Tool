"""Rechte nur vergeben oder entziehen, die man selbst hat (Issue #26)."""
from django.contrib.auth.models import Group, Permission, User
from django.test import TestCase
from django.urls import reverse

from .models import AutoGroupRule
from .tests import grant


def codes(holder):
    perms = holder.user_permissions if isinstance(holder, User) else holder.permissions
    return set(perms.filter(content_type__app_label='app').values_list('codename', flat=True))


class GrantLimitTests(TestCase):
    def setUp(self):
        # Gruppenverwalter ohne Prüfungs- und Einstellungsrechte
        self.manager = User.objects.create_user('verwalter')
        grant(self.manager, 'access_admin', 'manage_users', 'manage_groups', 'manage_theory')
        self.client.force_login(self.manager)
        self.target = User.objects.create_user('jugend', password='alt')
        self.strong = Group.objects.create(name='Prüfungsteam')
        self.strong.permissions.add(*Permission.objects.filter(codename__in=['access_admin', 'manage_exams']))
        self.weak = Group.objects.create(name='Theorie')
        self.weak.permissions.add(*Permission.objects.filter(codename__in=['manage_theory']))

    def users_post(self, **data):
        return self.client.post(reverse('admin_users'), {'user_id': self.target.pk, **data})

    def test_toggle_only_own_permissions(self):
        self.users_post(action='toggle_perm', perm_codename='manage_exams')
        self.assertEqual(codes(self.target), set())
        self.users_post(action='toggle_perm', perm_codename='manage_theory')
        self.assertEqual(codes(self.target), {'manage_theory'})
        # Entziehen eines fremden Rechts ebenfalls gesperrt
        grant(self.target, 'manage_settings')
        self.users_post(action='toggle_perm', perm_codename='manage_settings')
        self.assertIn('manage_settings', codes(self.target))

    def test_group_membership_only_for_own_rights(self):
        self.users_post(action='add_group', group_id=self.strong.pk)
        self.assertFalse(self.target.groups.filter(pk=self.strong.pk).exists())
        self.users_post(action='add_group', group_id=self.weak.pk)
        self.assertTrue(self.target.groups.filter(pk=self.weak.pk).exists())
        self.target.groups.add(self.strong)
        self.users_post(action='remove_group', group_id=self.strong.pk)
        self.assertTrue(self.target.groups.filter(pk=self.strong.pk).exists())

    def test_admin_group_and_account_takeover_blocked(self):
        admins = Group.objects.create(name='LA-Tool-Admins')
        admins.permissions.add(*Permission.objects.filter(codename__in=['access_admin', 'manage_settings']))
        self.users_post(action='make_admin')
        self.assertFalse(self.target.groups.filter(pk=admins.pk).exists())
        # Konto mit mehr Rechten: kein Passwort-Reset (Übernahme) und kein Löschen
        grant(self.target, 'access_admin', 'manage_exams')
        self.users_post(action='reset_password')
        self.target.refresh_from_db()
        self.assertTrue(self.target.check_password('alt'))
        self.users_post(action='delete_user')
        self.assertTrue(User.objects.filter(pk=self.target.pk).exists())

    def test_group_editor_keeps_foreign_rights_and_locks_rules(self):
        response = self.client.get(reverse('admin_autogroup_edit', args=[self.strong.pk]))
        self.assertTrue(response.context['group_locked'])
        self.assertContains(response, 'hast du selbst nicht')
        self.client.post(reverse('admin_autogroup_edit', args=[self.strong.pk]), {
            'group_name': 'Umbenannt', 'entra_group_ids_text': 'abc', 'divera_qual_ids': ['1'],
            'perms': ['manage_theory', 'manage_settings'],  # manage_exams fehlt, manage_settings nicht eigenes
        })
        self.strong.refresh_from_db()
        self.assertEqual(self.strong.name, 'Prüfungsteam')
        self.assertFalse(AutoGroupRule.objects.filter(group=self.strong).exists())
        # Eigene Rechte wie gewählt (access_admin abgewählt, manage_theory dazu); fremde: manage_exams bleibt,
        # manage_settings kommt nicht dazu
        self.assertEqual(codes(self.strong), {'manage_theory', 'manage_exams'})

    def test_no_self_escalation_via_own_group(self):
        self.manager.groups.add(self.weak)
        self.client.post(reverse('admin_autogroup_edit', args=[self.weak.pk]), {
            'group_name': 'Theorie', 'entra_group_ids_text': '', 'perms': ['manage_theory', 'manage_exams']})
        self.assertEqual(codes(self.weak), {'manage_theory'})
        self.manager = User.objects.get(pk=self.manager.pk)
        self.assertFalse(self.manager.has_perm('app.manage_exams'))

    def test_new_group_only_with_own_rights_and_no_takeover_by_name(self):
        self.client.post(reverse('admin_autogroup_create'), {
            'group_name': 'Neu', 'entra_group_ids_text': '', 'perms': ['manage_theory', 'manage_exams']})
        self.assertEqual(codes(Group.objects.get(name='Neu')), {'manage_theory'})
        self.client.post(reverse('admin_autogroup_create'), {
            'group_name': 'Prüfungsteam', 'entra_group_ids_text': 'x', 'perms': []})
        self.assertEqual(codes(self.strong), {'access_admin', 'manage_exams'})
        self.assertFalse(AutoGroupRule.objects.filter(group=self.strong).exists())

    def test_delete_stronger_group_blocked(self):
        self.client.post(reverse('admin_autogroup_delete', args=[self.strong.pk]), {'delete_group': '1'})
        self.assertTrue(Group.objects.filter(pk=self.strong.pk).exists())

    def test_users_page_shows_locked_controls(self):
        grant(self.target, 'manage_exams')
        html = self.client.get(reverse('admin_users')).content.decode()
        self.assertIn('Du hast dieses Recht selbst nicht', html)
        self.assertIn('nicht änderbar', html)  # Gruppe „Prüfungsteam“

    def test_superuser_unrestricted(self):
        boss = User.objects.create_superuser('chef', password='x')
        self.client.force_login(boss)
        self.users_post(action='toggle_perm', perm_codename='manage_exams')
        self.users_post(action='add_group', group_id=self.strong.pk)
        self.assertEqual(codes(self.target), {'manage_exams'})
        self.assertTrue(self.target.groups.filter(pk=self.strong.pk).exists())
